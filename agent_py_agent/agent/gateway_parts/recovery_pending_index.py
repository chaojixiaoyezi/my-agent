"""可重建恢复投影的有界位置与写前责任；不授予业务执行、结算或文件删除权。"""
from __future__ import annotations

import errno
import json
import logging
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path

from ..common.cache_freshness import cache_entry_trustworthy
from ..common.json_io import check_io_deadline, locked_json_path
from ..io.bounded_directory import directory_page as directory_page
from ..io.readonly_sqlite import (
    ProjectionReadUnavailableError as ProjectionReadUnavailableError,
)
from ..io.readonly_sqlite import (
    _projection_directory,
    _regular_file_stat,
    _regular_identity,
    projection_read_failure,
    projection_writer_directory,
    readonly_sqlite_connection,
)
from ..io.sqlite_connection import TrackedSQLiteConnection, sqlite_error_details
from ..io.sqlite_pool import (
    checkout_budgeted_writer,
    discard_budgeted_writer,
    open_budgeted_sqlite,
    sqlite_fd_sampling_slice,
)
from ..observability import health_metrics
from ..runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    RuntimeDatabaseRecoveryRequired,
    request_runtime_db_recovery,
    runtime_db_generation_guard,
    runtime_db_recovery_pending,
    runtime_db_recovery_requested_for,
)
from ..user_space import kept_files
from ._due_waker_index import register_ordered_waker
from .loop_health import segment_stage
from .request_ready_schema import READY_INDEX_FILENAME

_logger = logging.getLogger(__name__)
# SQLite 收尾时终态投影索引允许保留的日志大小。
_PROJECTION_JOURNAL_LIMIT = 1024 * 1024
_RECOVERY_INDEX_FILENAME = "recovery_pending.sqlite3"
# 专用索引名跨根目录有效；渠道索引按目录角色匹配，包含每个 owner 的宿主回送投影。
_WAL_PROJECTION_SUFFIXES = (
    (READY_INDEX_FILENAME,),
    (_RECOVERY_INDEX_FILENAME,),
    ("channel-delivery", "pending.sqlite3"),
    ("channel-delivery", "ingress", "index.sqlite3"),
)
# 投影能从请求文件重建，这两种恢复意图由打开方就地收尾。没写原因或别的原因属于可能还在跑的离线恢复，照旧拒绝。
_SELF_HEALED_INTENTS = ("connection_generation_conflict", "sqlite_structural_error")
_TERMINAL_QUARANTINE_RULE = "terminal-rule-2:"
# 网关终态记录停放状态值：等能力收尾到期，非完成、非隔离。
KEPT_CLOSEOUT_PARKED_STATUS = 3
# 目录即使静置也必须重新开始完整发现的最长间隔。
_RECOVERY_FULL_AUDIT_SECONDS = 3600
# S4-5：本进程写前登记的唤醒钩子，按 (根目录, 类别) 登记；维护车道空载退避时靠它在本进程写入后立即醒来。
_CHANGE_WAKERS: dict[tuple[str, str], tuple[Callable[..., None], ...]] = {}
_CHANGE_WAKERS_LOCK = threading.Lock()
# P3：进程内有界审计轮转游标，稳态无变更时免除每拍 SQLite 写事务。
_INPROC_AUDIT_CURSORS_LOCK = threading.Lock()
_INPROC_AUDIT_CURSORS: OrderedDict[tuple[str, tuple[int, int] | None, str], str] = OrderedDict()
# 进程内审计轮转游标 LRU 的容量上限，超出按最久未用淘汰。
_INPROC_AUDIT_MAX_CURSORS = 512

# 进程内有界目录扫描游标缓存，未完成目录页且无写变更时免除每页 SQLite 写事务。
_INPROC_SCAN_CURSORS_LOCK = threading.Lock()
_INPROC_SCAN_CURSORS: OrderedDict[
    tuple[str, str], tuple[tuple[int, int], str, str, str, tuple[str, ...]]
] = OrderedDict()
# 进程内扫描游标 LRU 的容量上限，超出按最久未用淘汰（连同对应的库标记）。
_INPROC_SCAN_MAX_CURSORS = 4096
# R5-D：进程内写代次令牌，键为库文件 (dev, ino)（恢复投影另带类别）。写事务退出后换成新的 object()，只比身份不计数，
#   并发写者各换各的，不会因丢失自增复用旧值。与下方空载证明同用扫描游标锁。
_WRITE_TOKENS: OrderedDict[tuple, object] = OrderedDict()
# 写代次令牌表的容量上限，超出按最久未用淘汰；淘汰后取到的是新令牌，只会让空载证明多读一次库。
_WRITE_TOKEN_MAX_ENTRIES = 512
# 只复用写者或维护快照已经核过的库身份和进展序号。淘汰即按有活处理；不作为空库证明或结算依据。
_PROGRESS_VIEWS: OrderedDict[tuple[Path, str], tuple[tuple[int, int], str]] = OrderedDict()
# R5-D：进程内空载证明（一次真实读库得到的“无事可做”结论及其前提），键为 (证明类别, dev, ino)。
_IDLE_PROOFS: OrderedDict[tuple, tuple] = OrderedDict()
# 空载证明表的容量上限，超出按最久未用淘汰。
_IDLE_PROOF_MAX_ENTRIES = 64
# 空载证明最长沿用秒数；到期必须重新读库。
_IDLE_PROOF_MAX_AGE_SECONDS = 30.0
# R5-D：本进程已确认“目录自上次完整发现以来没有未登记写入”的 (库身份, 类别) → 目录身份，同用扫描游标锁。
_DISCOVERY_CONFIRMED: OrderedDict[tuple, str] = OrderedDict()
# 发现确认表的容量上限，超出按最久未用淘汰；淘汰只会让该库回到精确目录戳比对。
_DISCOVERY_CONFIRMED_MAX_ENTRIES = 512
# 被唤醒时按名直接核对的待核记录最多这么多条；再多就不点名，按游标整页轮着办。
_NAMED_DEBT_MAX_COUNT = 8  # measured: 12-25 真实旧账核 8 条 0.05–0.07 秒，正好一片（0.075 秒）
# 进程内已知待核键集合与已结清库身份，与扫描游标同用 _INPROC_SCAN_CURSORS_LOCK。
_INPROC_PENDING_DEBT: OrderedDict[tuple[str, str], tuple[tuple[int, int], dict[str, int]]] = OrderedDict()
_INPROC_CLEAN_STATE: OrderedDict[tuple[str, str], tuple[tuple[int, int], object, object, float | None]] = OrderedDict()
_INPROC_TERMINAL_PUBLISHING: dict[tuple[str, str], list] = {}


@contextmanager
def publishing_terminal_projection(root: Path, request_id: str):
    key = (str(Path(root)), request_id)
    with _INPROC_SCAN_CURSORS_LOCK:
        state = _INPROC_TERMINAL_PUBLISHING.get(key)
        if state is None:
            _INPROC_TERMINAL_PUBLISHING[key] = [1, False]
        else:
            state[0] += 1
    try:
        yield
    finally:
        fire = False
        with _INPROC_SCAN_CURSORS_LOCK:
            state = _INPROC_TERMINAL_PUBLISHING.get(key)
            if state is not None:
                state[0] -= 1
                if state[0] <= 0:
                    _INPROC_TERMINAL_PUBLISHING.pop(key, None)
                    fire = bool(state[1])
        if fire:
            for waker in _CHANGE_WAKERS.get((key[0], "terminal"), ()):
                waker()
            for waker in _CHANGE_WAKERS.get((key[0], "terminal_target"), ()):
                waker(request_id)
            wake_terminal_waiters(Path(root), request_id)


def is_terminal_projection_publishing(root: Path, request_id: str) -> bool:
    with _INPROC_SCAN_CURSORS_LOCK:
        return (str(Path(root)), request_id) in _INPROC_TERMINAL_PUBLISHING


# 函数用途: 取一个库（或库内类别）当前的进程内写代次令牌；首次取时登记一个新令牌。
def projection_write_token(key: tuple) -> object:
    with _INPROC_SCAN_CURSORS_LOCK:
        token = _WRITE_TOKENS.get(key)
        if token is None:
            token = _WRITE_TOKENS[key] = object()
        _WRITE_TOKENS.move_to_end(key)
        while len(_WRITE_TOKENS) > _WRITE_TOKEN_MAX_ENTRIES:
            _WRITE_TOKENS.popitem(last=False)
        return token


# 函数用途: 在一次写事务退出（提交或回滚）之后换新令牌，使此前记下的空载证明失效。
def note_projection_write(key: tuple) -> None:
    with _INPROC_SCAN_CURSORS_LOCK:
        _WRITE_TOKENS[key] = object()
        _WRITE_TOKENS.move_to_end(key)
        while len(_WRITE_TOKENS) > _WRITE_TOKEN_MAX_ENTRIES:
            _WRITE_TOKENS.popitem(last=False)


# LLM: R5-D：WAL 文件头前 32 字节（含检查点序号与两个盐值）。WAL 每次从头重写都会换盐值重写文件头，不重写的提交只会
#   追加、使大小增长，所以“大小 + 文件头”在时间戳粗粒度的文件系统上也能看出任何进程的提交。SQLite 不对 -wal 加
#   POSIX 记录锁，本进程另开只读描述符再关闭不会释放本进程连接持有的锁（-shm 与主库会，所以不读它们）。
# 函数用途: 读取一个 SQLite 库的 WAL 文件头；不存在或读不到时返回 None。
def _wal_header(path: Path) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(f"{path}-wal", flags)
    except OSError:
        return None
    try:
        return os.pread(descriptor, 32, 0)
    except OSError:
        return None
    finally:
        os.close(descriptor)


# LLM: R5-D：空载证明的库文件族戳 = 已核读缓存同一套 O(1) 观测（叶目录身份、权限、属主与真实位置，主库单链接普通文件，
#   WAL/日志/恢复意图的完整版本，-shm/代次锁身份；父链换链接、权限漂移或侧车变化都会改戳）+ WAL 文件头 + “是否仍在
#   2 秒粗粒度窗口内”。窗口内立起的证明只沿用到戳离开窗口（标志翻转即戳变，重读一次库）：同一粗时间片里另一进程的
#   提交可能既不改大小也不改时间戳，这样最多晚 2 秒被看见；离开窗口后的提交必然改时间戳。末连接关闭并完成检查点时，WAL 与 SHM 可同时消失；
#   此时以主库完整版本和侧车缺席为证，不为读头另开主库 FD。重新开写会生成 WAL，若写后又关库则检查点改变主库版本。
#   文件戳只用于比较前提，不断言日志模式，首次证明仍须通过原读口。回滚日志、恢复意图、侧车不完整或观测失败不复用。
# 函数用途: 取一个 SQLite 库文件族的观测戳，首项为主库身份 (dev, ino)。
def database_files_stamp(path: Path) -> tuple | None:
    from ..io.verified_read_cache import projection_file_stamp as verified_files_stamp

    verified = verified_files_stamp(path)
    if verified is None:
        return None
    main, wal, journal, intent, shm, _generation = verified[2]
    if journal is not None or intent is not None or (wal is None) != (shm is None):
        return None
    if any(leaf is not None and (leaf[0] != stat.S_IFREG or leaf[2] != 1) for leaf in verified[2]):
        return None
    header = None
    if wal is not None:
        header = _wal_header(path)
        if header is None:
            return None
    young = any(leaf is not None and len(leaf) >= 9 and not cache_entry_trustworthy(max(leaf[7], leaf[8]))
                for leaf in verified[2])
    return (main[4], main[5]), verified, header, young


# LLM: 证明前提 = (本进程写代次令牌, 库文件戳)，必须在读库之前取得：读后才发生的任何写入都会换令牌或改戳。
#   证明可沿用的条件：令牌是同一个对象、库文件戳完全相同、未超过最长沿用时间。返回 (仍可沿用的证明或 None, 本次前提)。
# 函数用途: 取一条进程内空载证明，并给出本次读库要用的证明前提。
def idle_proof(key: tuple, token_key: tuple, stamp: tuple) -> tuple[tuple | None, tuple]:
    basis = (projection_write_token(token_key), stamp)
    with _INPROC_SCAN_CURSORS_LOCK:
        proof = _IDLE_PROOFS.get(key)
    if (proof is None or proof[0] is not basis[0] or proof[1] != stamp
            or not 0.0 <= time.monotonic() - proof[-1] < _IDLE_PROOF_MAX_AGE_SECONDS):
        return None, basis
    return proof, basis


# 函数用途: 读库得到空载结论后，按读库前取得的前提登记进程内证明（证明 = 前提 + 结论 + 单调钟证明时刻）。
def remember_idle_proof(key: tuple, basis: tuple, conclusion: tuple[object, ...]) -> None:
    with _INPROC_SCAN_CURSORS_LOCK:
        _IDLE_PROOFS[key] = (*basis, *conclusion, time.monotonic())
        _IDLE_PROOFS.move_to_end(key)
        while len(_IDLE_PROOFS) > _IDLE_PROOF_MAX_ENTRIES:
            _IDLE_PROOFS.popitem(last=False)


# LLM: 回执与终态的 canonical 写者全部经 write_json_file_atomic → record_canonical_change 写前登记（新键或改写都先成为
#   pending 行；终态没有改名移入，保留期只移出），所以本进程确认过目录之后，目录项的增删只需原登记与待核页处理，不再
#   因目录 mtime 变化重扫全目录。确认 = 本进程见到目录戳与记录完全相同，或本进程走完一轮发现。确认之前（进程刚启动、
#   库被换）仍按精确目录戳比对：回滚到旧版本、离线恢复或解包期间未登记写入的文件由启动后的这一轮发现找回。
#   目录换代（dev/ino 变化）立即重扫，整点全量扫描（scan_after / 终态 full_scan）仍是兜底。
# 函数用途: 判断最近一次完整发现扫描记下的目录戳是否仍覆盖当前目录。
def _discovery_covers(database_identity, kind: str, recorded: str, info: os.stat_result) -> bool:
    current = f"{info.st_dev}:{info.st_ino}"
    recorded = str(recorded or "")
    if not recorded.startswith(current + ":"):
        return False
    key = (database_identity, kind)
    with _INPROC_SCAN_CURSORS_LOCK:
        if database_identity is not None and _DISCOVERY_CONFIRMED.get(key) == current:
            _DISCOVERY_CONFIRMED.move_to_end(key)
            return True
    if recorded != f"{current}:{info.st_mtime_ns}:{info.st_ctime_ns}":
        return False
    _confirm_discovery(database_identity, kind, current)
    return True


# 函数用途: 记下本进程已确认某库某类别的目录覆盖（见到精确目录戳或走完一轮发现）。
def _confirm_discovery(database_identity, kind: str, directory_identity: str) -> None:
    if database_identity is None or not directory_identity:
        return
    with _INPROC_SCAN_CURSORS_LOCK:
        _DISCOVERY_CONFIRMED[(database_identity, kind)] = directory_identity
        _DISCOVERY_CONFIRMED.move_to_end((database_identity, kind))
        while len(_DISCOVERY_CONFIRMED) > _DISCOVERY_CONFIRMED_MAX_ENTRIES:
            _DISCOVERY_CONFIRMED.popitem(last=False)


def _resolved_db_key(path: Path) -> str:
    return str(path.absolute())


def _clear_inproc_scan_cursor(path: Path, db_identity: tuple[int, int] | None, kind: str) -> None:
    key = (_resolved_db_key(path), kind)
    with _INPROC_SCAN_CURSORS_LOCK:
        entry = _INPROC_SCAN_CURSORS.get(key)
        if entry is not None and entry[0] == db_identity:
            _INPROC_SCAN_CURSORS.pop(key, None)


def _get_inproc_scan_cursor(
    path: Path,
    db_identity: tuple[int, int] | None,
    kind: str,
    directory_identity: str,
    db_marker: tuple[str, ...],
) -> tuple[str, str, str] | None:
    if db_identity is None:
        return None
    key = (_resolved_db_key(path), kind)
    with _INPROC_SCAN_CURSORS_LOCK:
        entry = _INPROC_SCAN_CURSORS.get(key)
        if entry is None:
            return None
        if entry[0] != db_identity or entry[1] != directory_identity or entry[4] != db_marker:
            _INPROC_SCAN_CURSORS.pop(key, None)
            return None
        _INPROC_SCAN_CURSORS.move_to_end(key)
        return entry[1:4]


def _set_inproc_scan_cursor(
    path: Path,
    db_identity: tuple[int, int] | None,
    kind: str,
    directory_identity: str,
    cookie: str,
    pass_stamp: str,
    db_marker: tuple[str, ...],
) -> None:
    if db_identity is None:
        return
    key = (_resolved_db_key(path), kind)
    with _INPROC_SCAN_CURSORS_LOCK:
        _INPROC_SCAN_CURSORS[key] = (db_identity, directory_identity, cookie, pass_stamp, db_marker)
        _INPROC_SCAN_CURSORS.move_to_end(key)
        while len(_INPROC_SCAN_CURSORS) > _INPROC_SCAN_MAX_CURSORS:
            _INPROC_SCAN_CURSORS.popitem(last=False)


def _has_active_inproc_scan_cursor(
    path: Path,
    db_identity: tuple[int, int] | None,
    kind: str,
    db_marker: tuple[str, ...],
) -> bool:
    if db_identity is None:
        return False
    key = (_resolved_db_key(path), kind)
    with _INPROC_SCAN_CURSORS_LOCK:
        entry = _INPROC_SCAN_CURSORS.get(key)
        if entry is None or entry[0] != db_identity:
            return False
        if entry[4] != db_marker:
            _INPROC_SCAN_CURSORS.pop(key, None)
            return False
        return bool(entry[2])



def _get_inproc_audit_cursor(path: Path, db_identity: tuple[int, int] | None, kind: str, fallback: str) -> str:
    if db_identity is None:
        return fallback
    key = (str(path.absolute()), db_identity, kind)
    with _INPROC_AUDIT_CURSORS_LOCK:
        value = _INPROC_AUDIT_CURSORS.get(key)
        if value is not None:
            _INPROC_AUDIT_CURSORS.move_to_end(key)
            return value
    return fallback


def _set_inproc_audit_cursor(path: Path, db_identity: tuple[int, int] | None, kind: str, value: str) -> None:
    if db_identity is None:
        return
    key = (str(path.absolute()), db_identity, kind)
    with _INPROC_AUDIT_CURSORS_LOCK:
        _INPROC_AUDIT_CURSORS[key] = value
        _INPROC_AUDIT_CURSORS.move_to_end(key)
        while len(_INPROC_AUDIT_CURSORS) > _INPROC_AUDIT_MAX_CURSORS:
            _INPROC_AUDIT_CURSORS.popitem(last=False)


# LLM: 钩子只能做常数时间、不抛异常的事（如 Event.set）：它在 JSON 写者的写前登记之后、canonical 写入之前同步调用。
#   根目录按调用方给的路径字面比较，与写者从 canonical 路径反推的根不同拼写时不唤醒，由车道的空载封顶兜底。
# 函数用途: 登记一个本进程恢复投影变更的唤醒钩子，返回注销函数（可重复调用）。
def register_recovery_change_waker(root: Path, kind: str, waker: Callable[[], None]) -> Callable[[], None]:
    if kind not in {"terminal", "receipt"}:
        raise ValueError("invalid recovery projection kind")
    return register_ordered_waker(_CHANGE_WAKERS_LOCK, _CHANGE_WAKERS, (str(Path(root)), kind), waker)


def register_recovery_target_waker(root: Path, kind: str, waker: Callable[[str], None]) -> Callable[[], None]:
    """与原投影通知共用锁和注销协议；按类别向消费者传精确 request_id。"""
    if kind not in {"terminal", "receipt"}:
        raise ValueError("invalid recovery projection kind")
    return register_ordered_waker(_CHANGE_WAKERS_LOCK, _CHANGE_WAKERS, (str(Path(root)), f"{kind}_target"), waker)


def register_terminal_target_waker(root: Path, waker: Callable[[str], None]) -> Callable[[], None]:
    """与原投影通知共用锁和注销协议；只给需要精确提示的消费者传原请求文件名。"""
    return register_ordered_waker(_CHANGE_WAKERS_LOCK, _CHANGE_WAKERS, (str(Path(root)), "terminal_waiter"), waker)


# LLM: B5B：写等待“含失败”。with 体在拿到写权之前抛出（锁等待截止、忙、连接前核验失败）时，按请求到失败的时长
#   补记一次写等待；拿到写权之后的异常不在这里记（等待在拿到时已记，持有按原合同异常路径不记）。
# 函数用途: 包住投影写连接的建立过程，没拿到写权就失败时补记写等待。
@contextmanager
def _wait_observed_on_failure(path: Path, asked: float, granted):
    try:
        yield
    except BaseException:
        if not granted():
            health_metrics.SQLITE_DB_WRITE_WAIT.observe(health_metrics.monotonic() - asked, str(path))
        raise


def _uses_projection_wal(path: Path) -> bool:
    parts = path.parts
    return any(parts[-len(suffix):] == suffix for suffix in _WAL_PROJECTION_SUFFIXES)


# LLM: 仅供可重建投影使用。仅在同一跨进程锁内借用写连接，空闲连接交由统一连接池退休。
#   写等待从请求算到连接就绪（含取得写权之前的失败），写持有从就绪算到成功提交。
@contextmanager
def private_projection_connection(path: Path, *, blocking: bool = True, deadline: float | None = None,
                                  read_only: bool = False, existing_parent: bool = False):
    path = Path(path).absolute()
    is_wal_projection = _uses_projection_wal(path)
    if read_only:
        check_io_deadline(deadline)
        try:
            with readonly_sqlite_connection(
                path, blocking=blocking, deadline=deadline, stable_wal_snapshot=is_wal_projection,
            ) as db:
                yield db
        except ProjectionReadUnavailableError as error:
            if error.reason == "recovery_pending":
                settle_projection_conflict(path)
            raise
        except sqlite3.DatabaseError as error:
            if structurally_damaged(error):
                _confirm_projection_damage(path)
            raise
        return
    entered_lock = False
    deferred = None
    written: list[tuple[int, int]] = []
    try:
        check_io_deadline(deadline)
        asked = health_metrics.monotonic()
        granted = None
        # 显式非阻塞调用保持一次试锁；阻塞调用的两层锁与 SQLite 共用绝对截止。
        lock_options = {"deadline_s": deadline} if blocking and deadline is not None else {}
        directory_options = {"read_only": True} if existing_parent else {}
        lock_attempts: list[int] = []
        with _wait_observed_on_failure(path, asked, lambda: granted is not None), projection_writer_directory(
                path, **directory_options) as (parent_fd, verify, before_open), locked_json_path(
                path, blocking=blocking, **lock_options,
                birth_commit=(lambda _: _existing_parent_lock(path, parent_fd, verify)) if existing_parent
                else ((lambda fallback: _parent_fd_lock_birth(parent_fd, path.name + ".lock", fallback, lock_attempts))
                      if parent_fd is not None else None)):
            entered_lock = True
            try:
                check_io_deadline(deadline)
                verify()
                if runtime_db_recovery_pending(path):
                    _heal_projection_conflict(path, parent_fd)
                    _require_projection_generation(path)
                sidecars = _projection_sidecar_identities(path)
                info = _regular_file_stat(path)
                if info is None:
                    # 主库缺失仍有侧车时不能把无法核实的 WAL 当作新库内容。先落意图再搬走，中途退出也能接着收尾。
                    if any(sidecars):
                        _request_projection_generation_review(path)
                        _heal_projection_conflict(path, parent_fd)
                        _require_projection_generation(path)
                        sidecars = _projection_sidecar_identities(path)
                    # 先退休旧库，避免旧 SQLite 连接仍持有已摘除库的侧车。
                    discard_budgeted_writer(path)
                    from ..io.sqlite_scope import ensure_private_projection_birth

                    ensure_private_projection_birth(path, parent_fd=parent_fd)
                    info = _regular_file_stat(path)
                if info is None:
                    raise ValueError("projection identity missing before connect")
                identity = (info.st_dev, info.st_ino)
                # 权限收紧只操作元数据，不能为已打开库另开关裸 FD。
                if info.st_mode & 0o777 != 0o600 and not (existing_parent and os.name == "nt"):
                    os.chmod(path.name, 0o600, dir_fd=parent_fd, follow_symlinks=False)
                    verify()
                    if _regular_identity(path) != identity:
                        raise ValueError("projection identity changed during permission repair")
                timeout = _projection_busy_timeout(blocking, deadline)
                # R5-D：写事务退出后（提交或回滚）换新写代次令牌，使本库此前的进程内空载证明失效。
                written.append(identity)
                with checkout_budgeted_writer(
                    path, identity,
                    open_connection=lambda: _open_projection_writer(
                        path, identity, verify, info.st_size, timeout, active_wal=_has_projection_wal(sidecars),
                        is_wal_projection=is_wal_projection, before_open=before_open,
                    ),
                    prepare_close=lambda db: _prepare_projection_writer_close(db, path, identity),
                    retain_connection=lambda db: db._projection_checkpoint_disabled,
                ) as db:
                    old_sidecars = getattr(db, "_projection_sidecar_binding", None)
                    if _has_projection_wal(old_sidecars) and old_sidecars[1:] != sidecars[1:]:
                        _request_projection_generation_review(path)
                        _require_projection_generation(path)
                    # 每次借用共享本次锁截止时间，synchronous 按连接设置。
                    timeout_ms = int(_projection_busy_timeout(blocking, deadline) * 1000)
                    db.execute(f"PRAGMA busy_timeout={timeout_ms}").close()
                    synchronous = "NORMAL" if is_wal_projection else "FULL"
                    db.execute(f"PRAGMA synchronous={synchronous}").close()
                    try:
                        with db:
                            check_io_deadline(deadline)
                            granted = health_metrics.monotonic()
                            health_metrics.SQLITE_DB_WRITE_WAIT.observe(granted - asked, str(path))
                            yield db
                            # WAL 投影在下一阶段检查预算，已完成的发表须先提交。
                            if not is_wal_projection:
                                check_io_deadline(deadline)
                    except BlockingIOError as exc:
                        if exc.errno is not None or deadline is None or time.monotonic() < deadline:
                            raise
                        # 已成功回滚；先正常归还健康连接，避免到期后同步关闭并检查点。
                        deferred = exc
                    if granted is not None:
                        health_metrics.SQLITE_DB_WRITE_HOLD.observe(health_metrics.monotonic() - granted, str(path))
                    if not _has_projection_wal(old_sidecars):
                        _remember_projection_wal_binding(db, path, identity, old_sidecars, sidecars)
            except BlockingIOError:
                # 借用前的争用不能淘汰健康连接；借用者的失败由池在归还时释放。
                raise
            except BaseException as error:
                discard_budgeted_writer(path)
                if written and structurally_damaged(error):
                    _set_aside_damaged_projection(path, parent_fd, written[0], error)
                raise
        if deferred is not None:
            raise deferred
    except sqlite3.OperationalError as exc:
        if sqlite_error_details(exc).get("category") in {"busy", "locked"}:
            raise BlockingIOError(errno.EBUSY, "projection is busy", str(path)) from exc
        raise
    except (OSError, ValueError) as error:
        if not entered_lock and not isinstance(error, BlockingIOError):
            # 父链验证失败仍须收回旧连接。未获得路径锁或已有截止的调用方没有该租约。
            discard_budgeted_writer(path)
        raise
    finally:
        if written:
            note_projection_write(written[0])


def structurally_damaged(error: BaseException) -> bool:
    """SQLite 自己报的损坏。代次门的拒绝也带 SQLITE_CORRUPT，但那是主库和侧车不配套，由恢复意图收尾。"""
    return (isinstance(error, sqlite3.DatabaseError) and not isinstance(error, RuntimeDatabaseRecoveryRequired)
            and sqlite_error_details(error).get("category") == "structural")


def _confirm_projection_damage(path: Path) -> None:
    """只读快照报损坏时由持锁的写连接核实整库；确实坏了就沿写路径留存，误报则不动原库，由调用方上抛原错误。"""
    with private_projection_connection(path, blocking=False) as db:
        found = db.execute("PRAGMA quick_check(1)").fetchall()
        if [tuple(row) for row in found] != [("ok",)]:
            error = sqlite3.DatabaseError(f"projection quick_check failed: {tuple(found[0])[0]}")
            error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
            raise error


def set_aside_damaged_projection(path: Path, identity: tuple[int, int], error: BaseException) -> None:
    """不持路径锁的打开方确认主库损坏后调用；并发者可能已换好新库，锁内仍按原身份核对。"""
    with _projection_directory(path) as (parent_fd, _), locked_json_path(path, blocking=False):
        _set_aside_damaged_projection(path, parent_fd, identity, error)


def _set_aside_damaged_projection(path: Path, parent_fd: int | None, identity: tuple[int, int], error: BaseException) -> None:
    """请求目录才是正本。损坏的投影连同侧车改名留存，下一次打开按缺库重建；否则所有用户都一直得不到回答。

    只改名，不删除、不截断：别的线程还开着的旧连接继续指向原文件，下次借用时会因身份不符重新打开。
    """
    if _regular_identity(path) == identity:
        _move_projection_aside(path, parent_fd, error)


def _self_healed_intent(path: Path) -> str | None:
    for reason in _SELF_HEALED_INTENTS:
        if runtime_db_recovery_requested_for(path, reason):
            return reason
    return None


def settle_projection_conflict(path: Path) -> None:
    """因恢复意图读不到投影时调用。不少读口失败后不会再走到写口，所以读口也收尾；本次仍由调用方按原错误拒绝。"""
    if _self_healed_intent(path):
        with _projection_directory(path) as (parent_fd, _), locked_json_path(path, blocking=False):
            _heal_projection_conflict(path, parent_fd)


def _heal_projection_conflict(path: Path, parent_fd: int | None) -> None:
    """持路径锁收尾投影自己的恢复意图：整族改名留存，再清掉意图，之后按缺库重建。别人的意图不碰。

    代次门 EX 证明没有受守护的读连接还在用这一代；拿不到就按忙拒绝这一次，文件和意图都不动。中途退出时意图还在，下次接着收尾。
    """
    reason = _self_healed_intent(path)
    if reason is None:
        return
    discard_budgeted_writer(path)
    try:
        with runtime_db_generation_guard(path, exclusive=True, create_intent=False, consume_intent=True):
            _move_projection_aside(path, parent_fd, reason)
    except RuntimeDatabaseDeferred as error:
        raise BlockingIOError(errno.EBUSY, "projection generation is still in use", str(path)) from error


def _move_projection_aside(path: Path, parent_fd: int | None, reason: object) -> None:
    """先移侧车后移主库，中途退出时留下的仍是同一个主库，下次照样处理，不会出现只剩侧车的库。"""
    present = [suffix for suffix in ("-journal", "-wal", "-shm", "")
               if _regular_identity(path.with_name(path.name + suffix)) is not None]
    kept = f"{path.name}.damaged-{time.time_ns()}"
    for suffix in present:
        os.rename(path.name + suffix if parent_fd is not None else f"{path}{suffix}",
                  kept + suffix if parent_fd is not None else path.with_name(kept + suffix),
                  src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    if present:
        _logger.warning("GATEWAY_PROJECTION_SET_ASIDE path=%s kept_as=%s reason=%s next_action=rebuild_from_request_files",
                        path, kept, reason)


def _parent_fd_lock_birth(parent_fd: int, leaf: str, fallback, attempts: list[int]) -> int:
    from ..common.nofollow_fs import _open_lock_leaf

    attempts.append(1)
    if len(attempts) > 1:
        return fallback()
    descriptor = _open_lock_leaf(parent_fd, leaf, exclusive=False)
    try:
        if os.fstat(descriptor).st_mode & 0o077:
            os.fchmod(descriptor, 0o600)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _existing_parent_lock(path, parent_fd, verify):
    """登记后台请求时只允许出生锁叶子；目录被摘除后，禁止路径锁帮助重建它。"""
    from ..common.nofollow_fs import _open_lock_leaf, _open_private_lock_portable

    verify()
    leaf = path.name + ".lock"
    if parent_fd is None:
        return _open_private_lock_portable(path.parent, (leaf,), exclusive=False)
    descriptor = _open_lock_leaf(parent_fd, leaf, exclusive=False)
    try:
        if os.fstat(descriptor).st_mode & 0o077:
            os.fchmod(descriptor, 0o600)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _projection_busy_timeout(blocking: bool, deadline: float | None) -> float:
    if not blocking:
        return 0.0
    return max(0.0, deadline - time.monotonic()) if deadline is not None else 5.0


def _open_projection_writer(path: Path, identity: tuple, verify: Callable[[], None], size: int, timeout: float, *,
                            active_wal: bool, is_wal_projection: bool, before_open=None):
    if before_open is not None:
        before_open()
    # 淘汰上一代连接可能刚刚登记了混代意图；在打开 SQLite 之前再看一次。
    verify()
    _require_projection_generation(path)
    db = open_budgeted_sqlite(path, path.as_uri() + "?mode=rw", uri=True, timeout=timeout,
                              factory=TrackedSQLiteConnection, check_same_thread=False, cached_statements=0)
    try:
        verify()
        if _regular_identity(path) != identity:
            raise ValueError("projection identity changed during connect")
        # 池只保留能够禁用关闭检查点的物理连接。旧 SQLite/Python 继续短连接。
        db._projection_checkpoint_disabled = _set_projection_close_checkpoint(db, disabled=True)
        if active_wal:
            # 让 SQLite 按原生 WAL 快照检验 schema；不主动 checkpoint，也不扫描业务行。
            db.execute("SELECT rootpage FROM sqlite_master LIMIT 1").close()
        if size == 0:
            # 空库还没有数据页，可以在建表前设置增量回收。旧库需离线转换。
            db.execute("PRAGMA auto_vacuum=INCREMENTAL").close()
        if is_wal_projection and not projection_uses_wal(db):
            # SQLite 先原生恢复旧回滚日志，再切换库头。写门中禁止清除或绕过热日志。
            with closing(db.execute("PRAGMA journal_mode=WAL")) as cursor:
                if cursor.fetchone() != ("wal",):
                    raise BlockingIOError(errno.EBUSY, "projection WAL migration did not acquire SQLite write access")
        db.execute(f"PRAGMA journal_size_limit={_PROJECTION_JOURNAL_LIMIT}").close()
        db.execute("PRAGMA cache_size=-256").close()
        return db
    except BaseException:
        db.close()
        raise


def _projection_sidecar_identities(path: Path, *, require_owner: bool = False) -> tuple:
    return tuple(
        _regular_identity(path.with_name(path.name + suffix), require_owner=require_owner)
        for suffix in ("-journal", "-wal", "-shm")
    )


def projection_uses_wal(db: sqlite3.Connection) -> bool:
    # immutable 冷读的 PRAGMA 可能返回 delete，持久格式由只读连接的准入检查核实。
    if getattr(db, "_verified_cold_wal", False):
        return True
    with closing(db.execute("PRAGMA journal_mode")) as cursor:
        cursor.row_factory = None
        return cursor.fetchone() == ("wal",)


def _has_projection_wal(sidecars: tuple | None) -> bool:
    return sidecars is not None and sidecars[0] is None and all(sidecars[1:])


def _remember_projection_wal_binding(db: sqlite3.Connection, path: Path, identity: tuple,
                                     old_sidecars: tuple | None, sidecars: tuple) -> None:
    # journal_mode=WAL 能先改库头、到下一次实际写事务才生侧车。只在冷借用或待生 WAL 时补采样。
    if old_sidecars is not None and not _has_projection_wal(sidecars) and not db._projection_wal_awaiting_sidecars:
        return
    try:
        if _regular_identity(path) != identity:
            return
        observed = _projection_sidecar_identities(path)
        awaiting = False
        if not _has_projection_wal(observed):
            with closing(db.execute("PRAGMA journal_mode")) as cursor:
                cursor.row_factory = None
                awaiting = cursor.fetchone()[0] == "wal"
        db._projection_sidecar_binding = observed
        db._projection_wal_awaiting_sidecars = awaiting
    except (OSError, ValueError, sqlite3.Error):
        # 原事务已提交；缺少这份观察只能收紧后续退休准入，不能将已完成写入报告为失败。
        return


def _is_fresh_projection_wal(db: sqlite3.Connection, path: Path, old_main: tuple, new_main: tuple | None,
                             new_sidecars: tuple) -> bool:
    old_sidecars = getattr(db, "_projection_sidecar_binding", None)
    if new_main is None or not _has_projection_wal(old_sidecars) or not _has_projection_wal(new_sidecars):
        return False
    if not {new_main, *new_sidecars[1:]}.isdisjoint((old_main, *old_sidecars[1:])):
        return False
    # 新主库及其侧车必须全换代，且都属于当前身份，才交给原生 SQLite 核验。
    try:
        return (_regular_identity(path, require_owner=True) == new_main
                and _projection_sidecar_identities(path, require_owner=True) == new_sidecars)
    except (OSError, ValueError):
        return False


def _require_projection_generation(path: Path) -> None:
    if runtime_db_recovery_pending(path):
        error = RuntimeDatabaseRecoveryRequired(
            "connection_generation_conflict", effect_scope="projection_write", effect_outcome="not_started",
        )
        error.next_action = ("retry: the next open keeps the old files aside and rebuilds the projection from the request files"
                             if _self_healed_intent(path) else
                             "wait until the offline recovery that owns the recovery intent has finished, then retry")
        raise error


def _request_projection_generation_review(path: Path) -> None:
    # 混代意图沿原恢复门跨进程保留，由下一个拿到路径锁的打开方收尾；登记的人不删除、不搬动、不重放任何侧车。
    request_runtime_db_recovery(path, reason="connection_generation_conflict")


def _set_projection_close_checkpoint(db: sqlite3.Connection, *, disabled: bool) -> bool:
    option = getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None)
    configure = getattr(db, "setconfig", None)
    if option is None or configure is None:
        return False
    try:
        configure(option, disabled)
    except sqlite3.Error:
        return False
    return True


def _prepare_projection_writer_close(db: sqlite3.Connection, path: Path, identity: tuple) -> None:
    """只在父链可信且 WAL 属于原代时恢复 SQLite 正常关闭检查点。"""
    if not db._projection_checkpoint_disabled:
        return
    old_sidecars = getattr(db, "_projection_sidecar_binding", None)
    needs_review = False
    try:
        with _projection_directory(path, read_only=True, require_private_directory=False) as (parent_fd, verify):
            verify()
            info = _regular_file_stat(path)
            current = (info.st_dev, info.st_ino) if info is not None else None
            sidecars = _projection_sidecar_identities(path)
            if current == identity:
                needs_review = _has_projection_wal(old_sidecars) and old_sidecars[1:] != sidecars[1:]
                if (not needs_review and (not any(sidecars[1:]) or _has_projection_wal(old_sidecars))
                        and not runtime_db_recovery_pending(path)
                        and info.st_mode & 0o777 == 0o600 and info.st_uid == os.geteuid()
                        and parent_fd is not None and not os.fstat(parent_fd).st_mode & 0o077
                        and _projection_sidecar_identities(path, require_owner=True) == sidecars):
                    _set_projection_close_checkpoint(db, disabled=False)
                    return
            else:
                needs_review = any(sidecars) and not _is_fresh_projection_wal(db, path, identity, current, sidecars)
            if needs_review:
                _request_projection_generation_review(path)
    except (OSError, ValueError):
        if needs_review:
            # 意图落盘失败就保留禁 checkpoint 的登记，下一次退役再处理；不能放行新代。
            raise
        # 旧连接仍禁止关闭检查点；不向已失信的目录写恢复意图。
        return


def maintain_private_projection(db: sqlite3.Connection, *, max_pages: int = 16,
                                max_checkpoint_pages: int = 256) -> dict:
    """在低频维护中借用已锁定的写连接，先完成业务事务再调用。"""
    if type(max_pages) is not int or not 1 <= max_pages <= 256:
        raise ValueError("projection vacuum requires max_pages between 1 and 256 (not_started)")
    if type(max_checkpoint_pages) is not int or not 1 <= max_checkpoint_pages <= 1024:
        raise ValueError("projection checkpoint requires max_checkpoint_pages between 1 and 1024 (not_started)")
    if db.in_transaction:
        raise ValueError("projection maintenance requires a settled writer transaction (not_started)")
    mode = db.execute("PRAGMA auto_vacuum").fetchone()[0]
    before = db.execute("PRAGMA freelist_count").fetchone()[0]
    result = {"auto_vacuum": mode, "offline_rebuild_required": mode == 0, "vacuumed_pages": 0,
              "checkpoint": {"state": "no_wal"}}
    if mode == 2 and before:
        db.execute(f"PRAGMA incremental_vacuum({max_pages})").fetchall()
        db.commit()
        result["vacuumed_pages"] = before - db.execute("PRAGMA freelist_count").fetchone()[0]
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        return result

    # SQLite 的 PASSIVE 无页数参数。原写锁下只检查一段能落在预算内的 WAL。
    main = db.execute("PRAGMA database_list").fetchone()[2]
    wal = Path(main + "-wal")
    try:
        info = wal.lstat()
    except FileNotFoundError:
        return result
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("projection maintenance requires a single-link WAL (checkpoint=not_started)")
    size = info.st_size
    if size <= 32:
        return result
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    if size > 32 + max_checkpoint_pages * (page_size + 24):
        result["checkpoint"] = {"state": "over_budget"}
        return result
    busy, frames, written = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    result["checkpoint"] = {"state": "partial" if busy or frames != written else "complete",
                            "frames": frames, "written": written}
    return result


# LLM: 数据库键不授予路径权限；Unicode请求编号可保留，但只允许一个普通文件名片段。
# 函数用途: 在拼规范路径前拒绝投影键中的越目录、空键与跨平台特殊分隔符。
def projection_key(value: str) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."} or any(c in value for c in "/\\\0:"):
        raise ValueError("invalid recovery projection key")
    return value


# LLM: 指纹只是调度提示，不能作为终态或输入结算证明；缺失和非普通文件均不能产生执行许可。
# 函数用途: 无正文读取地记录规范文件的结构版本。
def projection_file_stamp(path: Path) -> str:
    if kept_files.active_ref(path) is not None:
        try:
            info = kept_files.stat_file(path)
        except FileNotFoundError:
            return "missing"
        return f"kept:{info.revision}:{info.st_size}:{info.st_mtime_ns}"
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: canonical file not present on disk
        return "missing"
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return "invalid"
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _kept_family_for_kind(kind: str) -> str:
    if kind == "receipt":
        return "gateway_input_receipt"
    if kind == "terminal":
        return "gateway_request_terminal"
    raise ValueError("invalid recovery projection kind")


def _kept_dir_for_kind(root: Path, kind: str) -> Path:
    if kind == "receipt":
        return root / "input_receipts"
    if kind == "terminal":
        return root / "requests" / "terminal"
    raise ValueError("invalid recovery projection kind")


def _to_kept_key(request_id: str) -> str:
    return f"{projection_key(request_id)}.json"


def _from_kept_key(key: str) -> str:
    return projection_key(key[:-5] if key.endswith(".json") else key)


def _recovery_read_failure(reason, detail, *, retryable=False):
    error = ProjectionReadUnavailableError(
        f"RECOVERY_PROJECTION_READ_UNAVAILABLE: {reason}: {detail}; effect_outcome=not_started; "
        "next_action=retry after recovery projection maintenance"
    )
    error.reason = reason
    error.retryable = retryable
    error.effect_scope = "projection_read"
    error.effect_outcome = "not_started"
    return error


# LLM: 只保存定位、版本与待核责任；写前登记先于canonical，确认必须在原路径锁内重读权威并按版本CAS。
# 类用途: 提供终态投影和输入回执的有界keyset队列、目录发现与逐页文件身份审计。
class RecoveryPendingIndex:
    # 构造只记录位置；明确的 canonical 写前登记才会启动写连接。
    def __init__(self, root: Path, *, blocking: bool = True, deadline: float | None = None,
                 _initial_change: tuple[str, str] | None = None) -> None:
        self.root = Path(root)
        self.blocking, self.deadline = blocking, deadline
        self.path = self.root / "projection_state" / _RECOVERY_INDEX_FILENAME
        # 本实例的刷新是否推进了目录发现游标（含走完一轮）；限时车道据此区分真进展与仅超时的空拍。
        self.discovery_advanced = False
        # 仅暴露小时级目录页中未换代的停放键，不单独遍历隔离表。
        self.terminal_held_review: tuple[tuple[str, int], ...] = ()
        # R5-D：本实例写事务里记过进展的类别；事务退出后换新该类别的进程内写代次令牌。
        self._changed_kinds: dict[str, str] = {}
        self._pending_added: list[tuple[str, str, int]] = []
        self._pending_cleared: list[tuple[str, str, int]] = []
        self._meta_touched_kinds: set[str] = set()
        if _initial_change is not None:
            self.begin(*_initial_change)

    def _is_kept(self) -> bool:
        return kept_files.is_enabled(self.root, scope="gateway")

    # LLM: blocking=False 说的是不等这一条记录的锁。库是大家轮着写的，一笔几毫秒，遇忙就放弃，同一件事下一轮又得重读重做。
    # 函数用途: 确认、放回、隔离一条记录时，最多为轮到自己写库等多久（毫秒）：这一轮剩多少等多少，没有期限就按库的统一设置。
    def _kept_wait_ms(self) -> int | None:
        check_io_deadline(self.deadline)
        return None if self.deadline is None else max(0, int((self.deadline - time.monotonic()) * 1000))

    def _kept_pending_pair(self, kind: str) -> tuple[int, int]:
        fam = _kept_family_for_kind(kind)
        return (
            kept_files.pending_counts(self.root, (fam,), pending_state=1).get(fam, 0),
            kept_files.pending_counts(self.root, (fam,), pending_state=2).get(fam, 0),
        )

    @contextmanager
    def connect(self):
        """写入和维护沿原独占门初始化；只读入口不进入这里。"""
        try:
            with private_projection_connection(self.path, blocking=self.blocking, deadline=self.deadline) as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version not in {0, 1}:
                    raise ValueError(f"unsupported recovery projection schema version: {version}")
                if version == 0:
                    db.executescript("""
                        BEGIN;
                        CREATE TABLE IF NOT EXISTS entries (
                            kind TEXT NOT NULL, request_id TEXT NOT NULL, version INTEGER NOT NULL,
                            pending INTEGER NOT NULL, stamp TEXT NOT NULL,
                            PRIMARY KEY(kind, request_id));
                        CREATE INDEX IF NOT EXISTS recovery_pending ON entries(kind, request_id)
                            WHERE pending=1;
                        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                        INSERT OR IGNORE INTO meta VALUES ('sequence', '0');
                        PRAGMA user_version=1;
                        COMMIT;
                    """)
                yield db
                tx_identity = _regular_identity(self.path)
            # 只有成功提交才算待核进展；回滚仍由底层库写令牌与文件戳使读缓存失效。
            if self._changed_kinds:
                identity = tx_identity
                for kind, progress in tuple(self._changed_kinds.items()):
                    if identity is not None:
                        note_projection_write((*identity, kind))
                    self._remember_progress(kind, identity, progress)
            if self._meta_touched_kinds:
                db_key = _resolved_db_key(self.path)
                for kind in tuple(self._meta_touched_kinds):
                    if tx_identity is not None:
                        note_projection_write((f"{kind}_idle", *tx_identity))
                    with _INPROC_SCAN_CURSORS_LOCK:
                        _INPROC_CLEAN_STATE.pop((db_key, kind), None)
            if self._pending_added or self._pending_cleared:
                self._apply_inproc_pending_changes(tx_identity)
        finally:
            self._changed_kinds.clear()
            self._pending_added.clear()
            self._pending_cleared.clear()
            self._meta_touched_kinds.clear()

    # 函数用途: 复用原快照的 progress_<kind>，外进程写入也能在下一次维护读时复位节拍。
    def _remember_progress(self, kind: str, identity: tuple[int, int] | None, progress: str) -> None:
        key = (self.path.absolute(), kind)
        with _INPROC_SCAN_CURSORS_LOCK:
            if identity is None:
                _PROGRESS_VIEWS.pop(key, None)
                return
            _PROGRESS_VIEWS[key] = (identity, progress)
            _PROGRESS_VIEWS.move_to_end(key)
            while len(_PROGRESS_VIEWS) > _WRITE_TOKEN_MAX_ENTRIES:
                _PROGRESS_VIEWS.popitem(last=False)

    def _current_progress(self, db, kind: str) -> int:
        if kind in self._changed_kinds:
            return int(self._changed_kinds[kind])
        return int(self._get(db, f"progress_{kind}", "0") or "0")

    def _apply_inproc_pending_changes(self, tx_identity: tuple[int, int] | None) -> None:
        db_key = _resolved_db_key(self.path)
        with _INPROC_SCAN_CURSORS_LOCK:
            if tx_identity is None:
                for kind, _, _ in self._pending_added:
                    _INPROC_PENDING_DEBT.pop((db_key, kind), None)
                    _INPROC_CLEAN_STATE.pop((db_key, kind), None)
                for kind, _, _ in self._pending_cleared:
                    _INPROC_PENDING_DEBT.pop((db_key, kind), None)
                    _INPROC_CLEAN_STATE.pop((db_key, kind), None)
                return
            for kind, request_id, progress in self._pending_added:
                key = (db_key, kind)
                _INPROC_CLEAN_STATE.pop(key, None)
                entry = _INPROC_PENDING_DEBT.get(key)
                if entry is None or entry[0] != tx_identity:
                    debt_map: dict[str, int] = {}
                    _INPROC_PENDING_DEBT[key] = (tx_identity, debt_map)
                else:
                    debt_map = entry[1]
                if request_id not in debt_map and len(debt_map) >= 128:
                    _INPROC_PENDING_DEBT.pop(key, None)
                    _INPROC_CLEAN_STATE.pop(key, None)
                    continue
                if progress > debt_map.get(request_id, -1):
                    debt_map[request_id] = progress
                _INPROC_PENDING_DEBT.move_to_end(key)
                while len(_INPROC_PENDING_DEBT) > _INPROC_AUDIT_MAX_CURSORS:
                    _INPROC_PENDING_DEBT.popitem(last=False)
            for kind, request_id, progress in self._pending_cleared:
                key = (db_key, kind)
                entry = _INPROC_PENDING_DEBT.get(key)
                if entry is None:
                    continue
                if entry[0] != tx_identity:
                    _INPROC_PENDING_DEBT.pop(key, None)
                    _INPROC_CLEAN_STATE.pop(key, None)
                    continue
                debt_map = entry[1]
                recorded = debt_map.get(request_id)
                if recorded is not None and progress >= recorded:
                    del debt_map[request_id]
                    if not debt_map:
                        _INPROC_PENDING_DEBT.pop(key, None)

    def _note_inproc_clean(self, kind: str, identity: tuple[int, int] | None, *,
                           scan_after: float | None = None) -> None:
        if identity is None:
            return
        key = (_resolved_db_key(self.path), kind)
        if scan_after is not None and not (0 < scan_after - time.time() <= _RECOVERY_FULL_AUDIT_SECONDS):
            with _INPROC_SCAN_CURSORS_LOCK:
                _INPROC_CLEAN_STATE.pop(key, None)
            return
        kind_token = projection_write_token((*identity, kind))
        idle_token = projection_write_token((f"{kind}_idle", *identity))
        with _INPROC_SCAN_CURSORS_LOCK:
            entry = _INPROC_PENDING_DEBT.get(key)
            if entry is not None:
                if entry[0] == identity and entry[1]:
                    return
                _INPROC_PENDING_DEBT.pop(key, None)
            scan_entry = _INPROC_SCAN_CURSORS.get(key)
            if scan_entry is not None and scan_entry[0] == identity and scan_entry[2]:
                return
            _INPROC_CLEAN_STATE[key] = (identity, kind_token, idle_token, scan_after)
            _INPROC_CLEAN_STATE.move_to_end(key)
            while len(_INPROC_CLEAN_STATE) > _INPROC_AUDIT_MAX_CURSORS:
                _INPROC_CLEAN_STATE.popitem(last=False)

    def invalidate_external_directory(self, kind: str) -> None:
        """外部进程直接改写目录或库后作废进程内已结清与目录确认缓存。"""
        db_key = _resolved_db_key(self.path)
        with _INPROC_SCAN_CURSORS_LOCK:
            clean_entry = _INPROC_CLEAN_STATE.pop((db_key, kind), None)
            if clean_entry is not None:
                _WRITE_TOKENS[(f"{kind}_idle", *clean_entry[0])] = object()
            stale_keys = [k for k in _DISCOVERY_CONFIRMED if len(k) == 2 and k[1] == kind]
            for k in stale_keys:
                _DISCOVERY_CONFIRMED.pop(k, None)
                if k[0] is not None:
                    _WRITE_TOKENS[(f"{kind}_idle", *k[0])] = object()

    def inproc_pending_state(self, kind: str, *, check_identity: bool = False) -> tuple[bool | None, tuple[str, ...]]:
        """返回进程内已知待核状态：(True, ids) 有债且全在这里，(True, ()) 多得点不完名，(False, ()) 已确认清零，(None, ()) 未知。"""
        if self._is_kept():
            rows = kept_files.pending_page(self.root, _kept_family_for_kind(kind), pending_state=1,
                                           limit=_NAMED_DEBT_MAX_COUNT + 1)
            if len(rows) > _NAMED_DEBT_MAX_COUNT:
                return True, ()  # 一次点不完名：调用方按游标整页轮着办，前面几条办不完也不挡后面的
            if rows:
                return True, tuple(_from_kept_key(k) for k, _m, _rev, _b in rows)
            return False, ()
        key = (_resolved_db_key(self.path), kind)
        with _INPROC_SCAN_CURSORS_LOCK:
            debt_entry = _INPROC_PENDING_DEBT.get(key)
            debt_identity = debt_entry[0] if debt_entry is not None else None
            debt_ids = tuple(debt_entry[1]) if debt_entry is not None and debt_entry[1] else ()
            clean_entry = _INPROC_CLEAN_STATE.get(key)
            scan_entry = _INPROC_SCAN_CURSORS.get(key)
        if not debt_ids and clean_entry is not None:
            saved_identity, saved_kind_token, saved_idle_token, saved_scan_after = clean_entry
            has_active_scan = scan_entry is not None and scan_entry[0] == saved_identity and bool(scan_entry[2])
            scan_due = (
                saved_scan_after is not None
                and not (0 < saved_scan_after - time.time() <= _RECOVERY_FULL_AUDIT_SECONDS)
            )
            if (has_active_scan or scan_due
                    or projection_write_token((*saved_identity, kind)) is not saved_kind_token
                    or projection_write_token((f"{kind}_idle", *saved_identity)) is not saved_idle_token):
                with _INPROC_SCAN_CURSORS_LOCK:
                    if _INPROC_CLEAN_STATE.get(key) is clean_entry:
                        _INPROC_CLEAN_STATE.pop(key, None)
                clean_entry = None
        if not debt_ids and clean_entry is None:
            return None, ()
        expected_identity = debt_identity if debt_ids else clean_entry[0]
        if check_identity:
            try:
                info = self.path.stat()
                current = (info.st_dev, info.st_ino)
            # absent: 取不到库的身份就当作不知道，下面作废缓存，改走完整核对
            except OSError:
                current = None
            if current != expected_identity:
                with _INPROC_SCAN_CURSORS_LOCK:
                    if _INPROC_PENDING_DEBT.get(key) is debt_entry and debt_entry is not None:
                        _INPROC_PENDING_DEBT.pop(key, None)
                    if _INPROC_CLEAN_STATE.get(key) is clean_entry:
                        _INPROC_CLEAN_STATE.pop(key, None)
                return None, ()
        if debt_ids:
            return True, debt_ids
        return False, ()

    # 函数用途: 只决定车道节拍，不开库、不探文件；同进程并发登记在快照后也会换代。
    def pending_signature(self, kind: str) -> tuple | None:
        if self._is_kept():
            return ("kept", kept_files.change_token(_kept_dir_for_kind(self.root, kind)))
        key = (self.path.absolute(), kind)
        with _INPROC_SCAN_CURSORS_LOCK:
            view = _PROGRESS_VIEWS.get(key)
        if view is None:
            return None
        identity, progress = view
        return identity, progress, projection_write_token((*identity, kind))

    @contextmanager
    def _read_snapshot(self, reader):
        # 先让原只读边界依据本次借用的进度回调区分预算中断和普通 SQL 异常。
        # 不能仅凭 SQLITE_INTERRUPT 或当前时钟推断截止，更不能提前丢掉回调证据。
        query_error = None
        try:
            with reader as db:
                try:
                    db.execute("BEGIN")
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    yield db, version
                except sqlite3.Error as error:
                    query_error = error
                    raise
        except sqlite3.Error as exc:
            # 只转换读门原样交回的查询异常；准入、收尾或读门另报的异常仍按原类型上抛。
            if exc is not query_error or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK:
                raise
            raise projection_read_failure(exc, self.path, "started") from exc
        finally:
            query_error = None

    @contextmanager
    def _read_connection(self):
        reader = readonly_sqlite_connection(self.path, blocking=False, deadline=self.deadline, stable_wal_snapshot=True)
        with self._read_snapshot(reader) as (db, version):
            if version != 1:
                raise _recovery_read_failure("schema_unavailable", f"user_version={version}, expected=1")
            yield db

    # LLM: 单个元数据值是游标提示，不是执行或结算裁决。
    # 函数用途: 在已持投影事务时读取持久位置。
    def _get(self, db, key: str, default: str = "") -> str:
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    # LLM: 不重写相同元数据，避免稳态轮询制造无效数据库写入。
    # 函数用途: 单点更新一个游标或维护时间。
    def _set(self, db, key: str, value) -> None:
        if key.endswith("_receipt"):
            self._meta_touched_kinds.add("receipt")
        elif key.endswith("_terminal"):
            self._meta_touched_kinds.add("terminal")
        db.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
                   "WHERE meta.value!=excluded.value", (key, str(value)))

    # LLM: 在同一个SQLite投影事务内维护O(1)隔离计数，下限归零，不改表结构。
    # 函数用途: 增减某种恢复投影当前的隔离计数元数据。
    def _adjust_quarantined_count(self, db, kind: str, delta: int) -> None:
        key = f"quarantined_{kind}"
        current = int(self._get(db, key, "0") or "0")
        self._set(db, key, max(0, current + delta))

    # LLM: T5A-05：与行状态变化同一事务递增本类进展计数（meta 的 progress_<kind>），O(1)，不改表结构与 schema 版本。
    #   只在本类待核状态真的变了时调用：新版本登记（写前登记、审计发现新指纹）、确认或删除一条非已结行、唤醒一条
    #   非待核行、隔离一条待核行；重复确认、重复唤醒与审计轮转都不算。
    # 函数用途: 记下本类恢复投影的一次持久进展。
    def _note_progress(self, db, kind: str) -> None:
        key = f"progress_{kind}"
        progress = str(int(self._get(db, key, "0") or "0") + 1)
        self._set(db, key, progress)
        self._changed_kinds[kind] = progress

    # LLM: 序号在同一跨进程投影事务内增长，旧tick不能确认更晚的canonical变化。
    # 函数用途: 取得一个耐久单调变更序号。
    def _next(self, db) -> int:
        value = int(self._get(db, "sequence", "0")) + 1
        self._set(db, "sequence", value)
        return value

    # LLM: 调用者必须先持原canonical路径锁；登记成功后即使写入/进程失败，也保留可重读责任。
    # 函数用途: 在规范提交之前登记一次可重放变更。
    def begin(self, kind: str, request_id: str) -> int:
        if self._is_kept():
            _kept_family_for_kind(kind)
            return 0
        with self.connect() as db:
            return self._begin(db, kind, request_id)

    # 单调责任只能在原可信连接内登记；构造和显式begin复用同一正文。
    def _begin(self, db, kind: str, request_id: str) -> int:
        request_id = projection_key(request_id)
        if kind not in {"terminal", "receipt"}:
            raise ValueError("invalid recovery projection kind")
        row = db.execute("SELECT pending FROM entries WHERE kind=? AND request_id=?", (kind, request_id)).fetchone()
        if row is not None and row[0] == 2:
            self._adjust_quarantined_count(db, kind, -1)
        version = self._next(db)
        db.execute("INSERT INTO entries VALUES (?,?,?,1,'') ON CONFLICT(kind,request_id) "
                   "DO UPDATE SET version=excluded.version,pending=1", (kind, request_id, version))
        self._note_progress(db, kind)
        self._pending_added.append((kind, request_id, self._current_progress(db, kind)))
        return version

    # LLM: 审计观察只唤醒变化行；相同stat不能反复制造新版本而饿死原恢复页。
    # 函数用途: 登记一条新发现或结构版本变化的文件。
    def _observe(self, db, kind: str, request_id: str, stamp: str, row) -> tuple[int, int]:
        if row is not None:
            # 规则升级只借现有的有界审计重验旧隔离，同规则同文件版本仍跳过。
            indexed_stamp = _TERMINAL_QUARANTINE_RULE + stamp if kind == "terminal" and row[1] == 2 else stamp
            if row[2] == indexed_stamp:
                return row[0], row[1]
        if row is not None and row[1] == 2:
            self._adjust_quarantined_count(db, kind, -1)
        version = self._next(db)
        db.execute("INSERT INTO entries VALUES (?,?,?,1,?) ON CONFLICT(kind,request_id) "
                   "DO UPDATE SET version=excluded.version,pending=1,stamp=excluded.stamp",
                   (kind, request_id, version, stamp))
        self._note_progress(db, kind)
        self._pending_added.append((kind, request_id, self._current_progress(db, kind)))
        return version, 1

    def _refresh_position(self, db, kind):
        names = ("audit", "identity", "cookie", "directory", "pass", "scan_after")
        keys = tuple(f"{name}_{kind}" for name in names)
        values = dict(db.execute("SELECT key,value FROM meta WHERE key IN (?,?,?,?,?,?)", keys))
        return tuple(values.get(key, "") for key in keys)

    def _page_entries(self, db, kind, keys):
        if not keys:
            return {}
        slots = ",".join("?" for _ in keys)
        rows = db.execute(f"SELECT request_id,version,pending,stamp FROM entries "
                          f"WHERE kind=? AND request_id IN ({slots})", (kind, *keys))
        return {key: (version, pending, stamp) for key, version, pending, stamp in rows}

    def _read_refresh_snapshot(self, kind: str, *, idle_directory: Path | None = None):
        """优先走只读连接读取刷新游标与待审计页，缺库或待迁移时再回退单次写连接。"""
        progress_key = f"progress_{kind}"

        def read_from(db):
            database_identity = _regular_identity(self.path)
            position = self._refresh_position(db, kind)
            if idle_directory is not None:
                count = self._idle_count(db, kind, idle_directory, position, database_identity)
                if count is not None and db.execute(
                    "SELECT 1 FROM entries WHERE kind=? AND pending=1 LIMIT 1", (kind,),
                ).fetchone() is None:
                    return ("idle_meta", position, database_identity, count)
            sequence = self._get(db, "sequence", "0")
            progress = self._get(db, progress_key, "0")
            self._remember_progress(kind, database_identity, progress)
            after = _get_inproc_audit_cursor(self.path, database_identity, kind, position[0])
            limit = 16 if self.deadline is not None else 128
            check_io_deadline(self.deadline)
            rows = db.execute("SELECT request_id,version,pending,stamp FROM entries "
                              "WHERE kind=? AND request_id>? ORDER BY request_id LIMIT ?", (kind, after, limit)).fetchall()
            if not rows and after:
                check_io_deadline(self.deadline)
                rows = db.execute("SELECT request_id,version,pending,stamp FROM entries "
                                  "WHERE kind=? ORDER BY request_id LIMIT ?", (kind, limit)).fetchall()
            return database_identity, position, sequence, progress, after, rows

        try:
            reader = private_projection_connection(
                self.path, blocking=self.blocking, deadline=self.deadline, read_only=True,
            )
            with self._read_snapshot(reader) as (db, version):
                if version == 1 and projection_uses_wal(db):
                    return read_from(db)
        except ProjectionReadUnavailableError as exc:
            if exc.reason not in {"projection_file_missing", "projection_permission_repair_required", "sqlite_hot_journal"}:
                if exc.retryable and not self.blocking:
                    raise BlockingIOError(errno.EBUSY, str(exc)) from exc
                raise
        with self.connect() as db:
            return read_from(db)

    # LLM: 各步耗时记入当前维护段的分段计时（loop_health.segment_stage，段外不记）：refresh_snapshot、refresh_dir_page、
    #   refresh_fresh_lookup、refresh_stamps（逐键 lstat）、refresh_recheck、refresh_commit，慢段日志据此区分目录页、
    #   lstat 与 SQLite 读写。输入对账与终态投影都在各自的 candidates 阶段内调用本函数，这些名字是 candidates 的细分，
    #   不与顶层阶段相加。只计时，不改读写顺序与事务边界。改动同步 test_wb_p5_refresh_stages。
    def refresh(self, kind: str, directory: Path, *, force: bool = False) -> tuple[tuple[str, int, int], ...]:
        """锁外扫描一个目录页及一页已知键，仅在有实际变更或目录游标推进时才开单次写事务。"""
        if kind not in {"terminal", "receipt"}:
            raise ValueError("invalid recovery projection kind")
        self.terminal_held_review = ()
        if self._is_kept():
            self.discovery_advanced = False
            if kind != "terminal":
                return ()
            database = kept_files.db_path_for_root(self.root, "gateway")
            identity = _regular_identity(database)
            after = _get_inproc_audit_cursor(database, identity, kind, "")
            names, next_after, eof = kept_files.listing_page(
                directory, "*.json", after=after, limit=16 if self.deadline is not None else 128)
            rows = self.versions(kind, (_from_kept_key(name) for name in names))
            self.terminal_held_review = tuple((key, rev) for key, rev, state in rows if state == 2)
            _set_inproc_audit_cursor(database, identity, kind, "" if eof else next_after)
            self.discovery_advanced = bool(names)
            return rows
        directory = Path(directory)
        with segment_stage("refresh_snapshot"):
            snapshot = self._read_refresh_snapshot(kind)
        return self._refresh_from_snapshot(kind, directory, snapshot, force=force)

    def _refresh_from_snapshot(self, kind, directory, snapshot, *, force,
                               fetch_page: tuple[str, int] | None = None,
                               page_out: list | None = None):
        database_identity, position, sequence, progress, after, rows = snapshot
        check_io_deadline(self.deadline)
        snapshot_sequence, snapshot_progress = sequence, progress
        db_after, previous_identity, db_cookie, directory_stamp, db_pass_stamp, scan_after = position
        db_marker = position[1:]

        try:
            info = directory.lstat()
        except FileNotFoundError:
            info = None
        if info is not None and not stat.S_ISDIR(info.st_mode):
            raise ValueError("recovery directory must not be a link")
        identity = (info.st_dev, info.st_ino) if info else None
        names, invalid = [], []
        scan = False
        complete = False
        next_cookie = ""
        directory_identity = ""
        pass_stamp = db_pass_stamp
        if info is not None:
            directory_identity = f"{info.st_dev}:{info.st_ino}"
            stamp = f"{directory_identity}:{info.st_mtime_ns}:{info.st_ctime_ns}"
            if previous_identity != directory_identity:
                db_cookie = ""
            cached_scan = _get_inproc_scan_cursor(
                self.path, database_identity, kind, directory_identity, db_marker,
            )
            if cached_scan is not None:
                cookie, pass_stamp = cached_scan[1], cached_scan[2]
            else:
                cookie = db_cookie
                pass_stamp = db_pass_stamp if cookie else stamp
            scan = bool(cookie or force or time.time() >= float(scan_after or 0)
                        or not _discovery_covers(database_identity, kind, directory_stamp, info))
            if scan:
                with segment_stage("refresh_dir_page"):
                    check_io_deadline(self.deadline)
                    options = {} if self.deadline is None else {"limit": 16}
                    names, next_cookie, complete = directory_page(directory, cookie, **options)
                pass_stamp = pass_stamp if cookie else stamp
        else:
            _clear_inproc_scan_cursor(self.path, database_identity, kind)

        if info is not None and not rows and not after and not scan:
            # 空页也无待发布的游标；并发进入的新责任由写前登记自身保留。
            check_io_deadline(self.deadline)
            return ()

        check_io_deadline(self.deadline)
        row_known = {projection_key(row[0]): row[1:] for row in rows}
        discovered = set()
        for name in names:
            if name.endswith(".json"):
                try:
                    discovered.add(projection_key(name[:-5]))
                except ValueError:
                    invalid.append(name)
        fresh_keys = discovered.difference(row_known)
        # 本页目录发现的键（不在审计页内）也按索引现值核对指纹：已索引的同名文件换代（如隔离回执被修好）
        #   须在本拍重新观测、立即解除隔离，不能等审计游标轮到它；指纹未变的键不触发写事务。
        known = dict(row_known)
        if fresh_keys:
            with segment_stage("refresh_fresh_lookup"), self._read_connection() as db:
                sequence = self._get(db, "sequence", "0")
                progress = self._get(db, f"progress_{kind}", "0")
                existing = self._page_entries(db, kind, fresh_keys)
                for key in sorted(fresh_keys):
                    known[key] = existing.get(key)
        with segment_stage("refresh_stamps"):
            observed = {}
            for key in known:
                check_io_deadline(self.deadline)
                observed[key] = projection_file_stamp(directory / f"{key}.json")
        check_io_deadline(self.deadline)

        def _needs_observe(key: str, original) -> bool:
            stamp_val = observed[key]
            if original is None:
                return stamp_val not in {"missing", "invalid"}
            indexed_stamp = _TERMINAL_QUARANTINE_RULE + stamp_val if kind == "terminal" and original[1] == 2 else stamp_val
            return original[2] != indexed_stamp

        # 发现键的文件已缺失或不可解析时留给审计页处理（与原语义同），不在本拍观测，也不因此开写事务。
        def _skip_fresh(key: str) -> bool:
            return key in fresh_keys and observed[key] in {"missing", "invalid"}

        if kind == "terminal" and scan and 0 < float(scan_after or 0) <= time.time():
            # 已知键审计页与目录页不同步。按真实目录页复核迟到的完成标记，每轮只看一次。
            self.terminal_held_review = tuple(
                (key, row[0]) for key in discovered
                if (row := known[key]) is not None and row[1] == 2 and not _needs_observe(key, row)
            )
        entries_need_write = any(_needs_observe(key, original) for key, original in known.items() if not _skip_fresh(key))
        next_after = rows[-1][0] if rows else ""
        if not entries_need_write and (not scan or (not force and not invalid and not complete)):
            current_rows = None
            if rows:
                with segment_stage("refresh_recheck"), self._read_connection() as db:
                    if (self._get(db, "sequence", "0"), self._get(db, f"progress_{kind}", "0")) != (
                        snapshot_sequence, snapshot_progress
                    ):
                        current_rows = self._page_entries(db, kind, row_known)
                    if fetch_page is not None and page_out is not None:
                        page_out.append(self._page(db, kind, fetch_page[0], fetch_page[1]))
                        self._last_quarantined_count = max(
                            0, int(self._get(db, f"quarantined_{kind}", "0") or "0"),
                        )
            audited = []
            for key, original in row_known.items():
                if current_rows is not None and current_rows.get(key) != original:
                    continue
                audited.append((key, original[0], original[1]))
            # 仅在全页无新增/变更/异常且未到 EOF 时推进内存游标，免除每页 SQLite 写事务。
            check_io_deadline(self.deadline)
            if scan:
                _set_inproc_scan_cursor(
                    self.path, database_identity, kind, directory_identity, next_cookie, pass_stamp, db_marker,
                )
                self.discovery_advanced = True
                # 目录续扫只使“可跳过读库”证明失效，不能冒充待核行变更。
                if database_identity is not None:
                    note_projection_write((f"{kind}_idle", *database_identity))
            _set_inproc_audit_cursor(self.path, database_identity, kind, next_after)
            return tuple(audited)

        with segment_stage("refresh_commit"), self.connect() as db:
            # 先复核原目录及游标，避免重建或并发读页回退维护水位。
            if _regular_identity(self.path) != database_identity or self._refresh_position(db, kind) != position:
                _clear_inproc_scan_cursor(self.path, database_identity, kind)
                return ()
            try:
                current = directory.lstat()
            except FileNotFoundError:
                current = None
            if current is not None and not stat.S_ISDIR(current.st_mode):
                _clear_inproc_scan_cursor(self.path, database_identity, kind)
                return ()
            if identity != ((current.st_dev, current.st_ino) if current else None):
                _clear_inproc_scan_cursor(self.path, database_identity, kind)
                return ()
            audited = []
            new_row_safe = self._get(db, "sequence", "0") == sequence
            # 规范写者持同一把独占锁，单条有界 SELECT 即可取得各键的当前版本。
            current_rows = self._page_entries(db, kind, known)
            for key, original in known.items():
                check_io_deadline(self.deadline)
                current_row = current_rows.get(key)
                if original != current_row or (original is None and not new_row_safe):
                    continue
                if _skip_fresh(key):
                    continue
                if _needs_observe(key, current_row):
                    version, pending = self._observe(db, kind, key, observed[key], current_row)
                else:
                    version, pending = current_row[0], current_row[1]
                if key not in fresh_keys:
                    audited.append((key, version, pending))
            if db_after != next_after:
                self._set(db, f"audit_{kind}", next_after)
            if scan and new_row_safe:
                if invalid:
                    self._set(db, f"invalid_{kind}", json.dumps(
                        {"count": len(invalid), "names": invalid[:8]}, ensure_ascii=False))
                self._set(db, f"identity_{kind}", directory_identity)
                self._set(db, f"pass_{kind}", pass_stamp)
                self._set(db, f"cookie_{kind}", "" if complete else next_cookie)
                if complete:
                    self._set(db, f"directory_{kind}", pass_stamp)
                    self._set(db, f"scan_after_{kind}", time.time() + _RECOVERY_FULL_AUDIT_SECONDS)
        if scan:
            _clear_inproc_scan_cursor(self.path, database_identity, kind)
            self.discovery_advanced = self.discovery_advanced or new_row_safe
            if database_identity is not None:
                note_projection_write((f"{kind}_idle", *database_identity))
            if complete and new_row_safe:
                _confirm_discovery(database_identity, kind, directory_identity)
        _set_inproc_audit_cursor(self.path, database_identity, kind, next_after)
        if invalid:
            _logger.warning("RECOVERY_DISCOVERY_INVALID_NAMES directory=%s names=%r", directory, invalid[:8])
        return tuple(audited)

    # LLM: 候选只取pending部分索引并按持久调用方位置轮转；坏行或不断插入的新前缀不能重置旧积压。
    # 函数用途: 取得至多128个待核键及其确切版本。
    def page(self, kind: str, *, after: str = "", limit: int = 128) -> tuple[tuple[str, int], ...]:
        if self._is_kept():
            fam = _kept_family_for_kind(kind)
            count = max(0, min(128, int(limit)))
            after_key = f"{after}.json" if after else ""
            rows = kept_files.pending_page(self.root, fam, pending_state=1, after=after_key, limit=count)
            if len(rows) < count and after_key:
                wrap_rows = kept_files.pending_page(self.root, fam, pending_state=1, after="", limit=count - len(rows))
                rows = (*rows, *(r for r in wrap_rows if r[0] <= after_key))
            return tuple((_from_kept_key(k), ver) for k, _m, ver, _b in rows)
        with self._read_connection() as db:
            return self._page(db, kind, after, limit)

    def _page(self, db, kind, after, limit):
        count = max(0, min(128, int(limit)))
        rows = db.execute("SELECT request_id,version FROM entries WHERE kind=? AND pending=1 "
                          "AND request_id>? ORDER BY request_id LIMIT ?", (kind, after, count)).fetchall()
        if len(rows) < count and after:
            check_io_deadline(self.deadline)
            rows += db.execute("SELECT request_id,version FROM entries WHERE kind=? AND pending=1 "
                               "AND request_id<=? ORDER BY request_id LIMIT ?",
                               (kind, after, count-len(rows))).fetchall()
        return tuple((projection_key(key), version) for key, version in rows)

    # LLM: R5-D：回执域与终态域空载证明的进程内沿用。可沿用的前提：本进程该类别写代次令牌未换、库文件戳（任何进程的
    #   提交都会改）与该类目录戳（dev/ino/mtime/ctime）都与读库前相同，没有恢复意图，整点全量扫描未到期，证明未超龄。
    #   目录一变就回到原读库路径读一次待核页（不再触发全目录重扫）。返回 (None, 隔离数) 表示可沿用；(读库前前提, None)
    #   供读后登记；库或目录不可观测时返回 None。
    # 函数用途: 不开库地判断一类恢复投影是否仍空载，或为本次读库准备证明前提。
    def _kind_idle_proof(self, kind: str, directory: Path):
        stamp = database_files_stamp(self.path)
        try:
            info = directory.lstat()
        except OSError:
            return None
        if stamp is None or not stat.S_ISDIR(info.st_mode):
            return None
        identity = stamp[0][:2]
        key = (f"{kind}_idle", *identity)
        # 内存中的发现游标不一定改 WAL。独立令牌保留原必读屏障，避免并发读者重新发布旧证明。
        observed = (stamp, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns), projection_write_token(key))
        proof, basis = idle_proof(key, (*identity, kind), observed)
        if proof is not None and time.time() < proof[2] and not runtime_db_recovery_pending(self.path):
            return None, proof[3]
        return (key, basis), None

    # 函数用途: 读库证明一类恢复投影空载后，按读库前取到的前提登记进程内证明。
    def _remember_kind_idle(self, proof, position, count: int) -> None:
        if proof is None or proof[0] is None:
            return
        try:
            scan_after = float(position[5] or 0)
        except (TypeError, ValueError, IndexError):
            return
        remember_idle_proof(*proof[0], (scan_after, count))

    def _idle_count_for_position(self, kind, directory, position, database_identity, quarantined: int) -> int | None:
        _, identity, cookie, stamp, _, scan_after = position
        if cookie or not 0 < float(scan_after or 0) - time.time() <= _RECOVERY_FULL_AUDIT_SECONDS:
            return None
        if _has_active_inproc_scan_cursor(self.path, database_identity, kind, position[1:]):
            return None
        try:
            info = directory.lstat()
        except FileNotFoundError:
            return None
        current = f"{info.st_dev}:{info.st_ino}"
        if (not stat.S_ISDIR(info.st_mode) or identity != current
                or not _discovery_covers(database_identity, kind, stamp, info)):
            return None
        return quarantined

    def maintenance_page(self, kind: str, directory: Path, *, after: str, limit: int,
                         audit_due: bool = False) -> tuple[tuple[tuple[str, int], ...], int | None]:
        """同一快照领取已登记页。仅完整静置的空页附带隔离计数，写者仍走原登记和确认。"""
        from ..io.verified_read_cache import read_verified_projection_keys

        if kind not in {"terminal", "receipt"} or limit <= 0:
            raise ValueError("invalid recovery maintenance page")
        self._last_quarantined_count = None
        if self._is_kept():
            page = self.page(kind, after=after, limit=limit)
            if page or (kind == "terminal" and audit_due):
                return page, None
            pending, quarantined = self._kept_pending_pair(kind)
            self._last_quarantined_count = quarantined
            return (), None if pending else quarantined  # 刚看完空页又来了一条：不能说已经都结清
        # 回执先发现再领取，非空时沿用同一次快照推进发现；终态先领取，不能让慢审计饿死已登记页。
        if kind == "receipt":
            snapshot = None
            proof = None
            with segment_stage("refresh_snapshot"):
                if not audit_due:
                    # R5-D：先用进程内空载证明（约 3 次 lstat、不开库）；证明失效才走原只读快照，读库前先取写代次令牌。
                    proof = self._kind_idle_proof(kind, directory)
                    if proof is not None and proof[0] is None:
                        return (), proof[1]

                    class _ReceiptSnapshotBypass(Exception):
                        __slots__ = ("snapshot",)

                        def __init__(self, snap):
                            self.snapshot = snap

                    def _probe_receipt_idle(_key):
                        snap = self._read_refresh_snapshot(kind, idle_directory=directory)
                        if isinstance(snap, tuple) and len(snap) == 4 and snap[0] == "idle_meta":
                            return snap[1:]
                        raise _ReceiptSnapshotBypass(snap)

                    try:
                        pos, db_id, q_count = read_verified_projection_keys(
                            self.path, ("idle_receipt",), _probe_receipt_idle, scope=str(self.path.parent),
                        )["idle_receipt"]
                    except _ReceiptSnapshotBypass as bypassed:
                        snapshot = bypassed.snapshot
                    else:
                        cached_idle = self._idle_count_for_position(kind, directory, pos, db_id, q_count)
                        if cached_idle is not None:
                            self._remember_kind_idle(proof, pos, cached_idle)
                            self._note_inproc_clean(kind, db_id, scan_after=float(pos[5] or 0))
                            return (), cached_idle
                if snapshot is None:
                    snapshot = self._read_refresh_snapshot(kind, idle_directory=None if audit_due else directory)
            if isinstance(snapshot, tuple) and len(snapshot) == 4 and snapshot[0] == "idle_meta":
                self._remember_kind_idle(proof, snapshot[1], snapshot[3])
                self._note_inproc_clean(kind, snapshot[2], scan_after=float(snapshot[1][5] or 0))
                return (), snapshot[3]
            fetched: list[tuple[tuple[str, int], ...]] = []
            self._refresh_from_snapshot(
                kind, directory, snapshot, force=False, fetch_page=(after, limit), page_out=fetched,
            )
            if fetched:
                return fetched[0], None
            with self._read_connection() as db:
                page = self._page(db, kind, after, limit)
                self._last_quarantined_count = max(0, int(self._get(db, f"quarantined_{kind}", "0") or "0"))
                return page, None
        if not audit_due:
            # R5-D：终态域同用进程内空载证明；证明失效才走原只读快照，读库前先取写代次令牌。
            proof = self._kind_idle_proof(kind, directory)
            if proof is not None and proof[0] is None:
                return (), proof[1]

            class _TerminalPageBypass(Exception):
                __slots__ = ("result",)

                def __init__(self, result):
                    self.result = result

            def _probe_terminal_idle(_key):
                with self._read_connection() as db:
                    page = self._page(db, kind, after, limit)
                    if not page and projection_uses_wal(db):
                        pos = self._refresh_position(db, kind)
                        db_id = _regular_identity(self.path)
                        q_count = max(0, int(self._get(db, f"quarantined_{kind}", "0") or "0"))
                        return (pos, db_id, q_count)
                # 非空页不入缓存，但仍需正常退出读事务，完成截止时间与来源复核。
                raise _TerminalPageBypass((page, None))

            try:
                pos, db_id, q_count = read_verified_projection_keys(
                    self.path, ("idle_terminal",), _probe_terminal_idle, scope=str(self.path.parent),
                )["idle_terminal"]
            except _TerminalPageBypass as bypassed:
                return bypassed.result
            idle_count = self._idle_count_for_position(kind, directory, pos, db_id, q_count)
            if idle_count is not None:
                self._remember_kind_idle(proof, pos, idle_count)
                self._note_inproc_clean(kind, db_id, scan_after=float(pos[5] or 0))
            return (), idle_count
        with self._read_connection() as db:
            page = self._page(db, kind, after, limit)
            if page or audit_due or not projection_uses_wal(db):
                return page, None
            return (), self._idle_count(db, kind, directory, self._refresh_position(db, kind),
                                        _regular_identity(self.path))

    def page_with_terminal_work_state(
        self, *, after: str = "", limit: int = 128,
    ) -> tuple[tuple[tuple[str, int], ...], tuple[bool, int] | None]:
        """同一只读快照领取终态页；页为空时顺带返回 work_state，免除同拍二次建连。"""
        if self._is_kept():
            page = self.page("terminal", after=after, limit=limit)
            if page:
                return page, None
            pending, quarantined = self._kept_pending_pair("terminal")
            return (), (pending == 0, quarantined)
        with self._read_connection() as db:
            page = self._page(db, "terminal", after, limit)
            if page:
                return page, None
            count = int(self._get(db, "quarantined_terminal", "0") or "0")
            caught = self._caught_up(db, "terminal")
            if caught:
                pos = self._refresh_position(db, "terminal")
                db_id = _regular_identity(self.path)
                if self._idle_count(db, "terminal", self.root / "requests" / "terminal", pos, db_id) is not None:
                    self._note_inproc_clean("terminal", db_id, scan_after=float(pos[5] or 0))
            return page, (caught, count)

    def _idle_count(self, db, kind, directory, position, database_identity) -> int | None:
        _, identity, cookie, stamp, _, scan_after = position
        if cookie or not 0 < float(scan_after or 0) - time.time() <= _RECOVERY_FULL_AUDIT_SECONDS:
            return None
        if _has_active_inproc_scan_cursor(self.path, database_identity, kind, position[1:]):
            return None
        try:
            info = directory.lstat()
        except FileNotFoundError:
            return None
        current = f"{info.st_dev}:{info.st_ino}"
        if (not stat.S_ISDIR(info.st_mode) or identity != current
                or not _discovery_covers(database_identity, kind, stamp, info)):
            return None
        return max(0, int(self._get(db, f"quarantined_{kind}", "0") or "0"))

    # LLM: 调用方在canonical原锁内已复核当前权威；只确认领取版本，不能清掉tick期间更晚的写前登记。
    # 函数用途: CAS确认单条恢复投影，保留并发提交的新责任。
    def acknowledge(self, kind: str, request_id: str, version: int, stamp: str) -> bool:
        if self._is_kept():
            if kind == "terminal":
                from .recovery import _ack_kept_terminal_marker

                return _ack_kept_terminal_marker(self, _to_kept_key(request_id), version)
            return kept_files.set_pending_cas(_kept_dir_for_kind(self.root, kind) / _to_kept_key(request_id), 0, expected_revision=version, wait_ms=self._kept_wait_ms())
        key = projection_key(request_id)
        with self.connect() as db:
            row = db.execute("SELECT pending FROM entries WHERE kind=? AND request_id=? AND version=?",
                             (kind, key, version)).fetchone()
            result = db.execute("UPDATE entries SET pending=0,stamp=? WHERE kind=? AND request_id=? AND version=?",
                                (stamp, kind, key, version))
            if result.rowcount == 1 and row is not None and row[0] == 2:
                self._adjust_quarantined_count(db, kind, -1)
            if result.rowcount == 1 and row is not None and row[0] != 0:
                self._note_progress(db, kind)
            if result.rowcount == 1:
                self._pending_cleared.append((kind, key, self._current_progress(db, kind)))
            return result.rowcount == 1

    def forget_unpublished_terminal(self, request_id: str, version: int) -> bool:
        """只清已缺席的调度引用；不读取正文、不确认终态，也不删除任何锁。"""
        if self._is_kept():
            return kept_files.delete_row_cas(_kept_dir_for_kind(self.root, "terminal") / _to_kept_key(request_id), expected_revision=version, wait_ms=self._kept_wait_ms())
        key = projection_key(request_id)
        canonical = self.root / "requests" / "terminal" / f"{key}.json"
        # 原写者先持 canonical 锁，再经同一索引写门登记，最后发表。已登记未发表的
        # 写者必有侧锁；门内新到的写者不能先登记。只做 lstat，不反向等待路径锁。
        with self.connect() as db:
            if (projection_file_stamp(canonical.with_name(canonical.name + ".lock")) != "missing"
                    or projection_file_stamp(canonical) != "missing"):
                return False
            self._forget_version(db, "terminal", key, version)
            return True

    def forget(self, kind: str, request_id: str, version: int) -> None:
        """调用方在原路径锁内确认松散文件已经不存在。"""
        if self._is_kept():
            kept_files.delete_row_cas(_kept_dir_for_kind(self.root, kind) / _to_kept_key(request_id), expected_revision=version, wait_ms=self._kept_wait_ms())
            return
        key = projection_key(request_id)
        with self.connect() as db:
            self._forget_version(db, kind, key, version)

    def _forget_version(self, db, kind, key, version):
        row = db.execute("SELECT pending FROM entries WHERE kind=? AND request_id=? AND version=?",
                         (kind, key, version)).fetchone()
        result = db.execute("DELETE FROM entries WHERE kind=? AND request_id=? AND version=?",
                            (kind, key, version))
        if result.rowcount == 1 and row is not None and row[0] == 2:
            self._adjust_quarantined_count(db, kind, -1)
        if result.rowcount == 1 and row is not None and row[0] != 0:
            self._note_progress(db, kind)
        if result.rowcount == 1:
            self._pending_cleared.append((kind, key, self._current_progress(db, kind)))

    # LLM: 标记/答复损坏只唤醒已知键；不构造终态、不发业务IO、不清其它待办。
    # 函数用途: 将已知完成投影重新排入有界恢复队列。
    def wake(self, kind: str, request_id: str, version: int) -> None:
        if self._is_kept():
            kept_files.set_pending_cas(_kept_dir_for_kind(self.root, kind) / _to_kept_key(request_id), 1, expected_revision=version, wait_ms=self._kept_wait_ms())
            return
        key = projection_key(request_id)
        with self.connect() as db:
            row = db.execute("SELECT pending FROM entries WHERE kind=? AND request_id=? AND version=?",
                             (kind, key, version)).fetchone()
            result = db.execute("UPDATE entries SET pending=1 WHERE kind=? AND request_id=? AND version=?",
                                (kind, key, version))
            if result.rowcount == 1 and row is not None and row[0] == 2:
                self._adjust_quarantined_count(db, kind, -1)
            if result.rowcount == 1 and row is not None and row[0] != 1:
                self._note_progress(db, kind)
            if result.rowcount == 1:
                self._pending_added.append((kind, key, self._current_progress(db, kind)))

    # LLM: 隔离只更新本页领取版本且仍待核的记录；同一事务维护O(1)隔离计数，不升schema版以保回滚兼容。
    # 函数用途: CAS把连续确定性坏账的待核项移出活跃页，等待文件指纹变化后再唤醒。
    def quarantine(self, kind: str, request_id: str, version: int, stamp: str) -> bool:
        if kind not in {"terminal", "receipt"}:
            raise ValueError("invalid recovery projection kind")
        if self._is_kept():
            return kept_files.set_pending_cas(_kept_dir_for_kind(self.root, kind) / _to_kept_key(request_id), 2, expected_revision=version, wait_ms=self._kept_wait_ms())
        if kind == "terminal":
            stamp = _TERMINAL_QUARANTINE_RULE + stamp
        key = projection_key(request_id)
        with self.connect() as db:
            result = db.execute(
                "UPDATE entries SET pending=2,stamp=? WHERE kind=? AND request_id=? AND version=? AND pending=1",
                (stamp, kind, key, version),
            )
            if result.rowcount == 1:
                self._adjust_quarantined_count(db, kind, 1)
                self._note_progress(db, kind)
                self._pending_cleared.append((kind, key, self._current_progress(db, kind)))
                return True
            return False

    # LLM: 仅读meta中持久化的O(1)计数，不扫描entries表；未知kind立即拒绝。
    # 函数用途: 常数时间返回当前处于隔离态的恢复项总数。
    def quarantined_count(self, kind: str) -> int:
        if kind not in {"terminal", "receipt"}:
            raise ValueError("invalid recovery projection kind")
        if self._is_kept():
            return self._kept_pending_pair(kind)[1]
        with self._read_connection() as db:
            return max(0, int(self._get(db, f"quarantined_{kind}", "0") or "0"))

    # 函数用途: 只读取指定键的当前版本与待核态，供停放到期按键复核；索引里已没有的键不返回。
    def versions(self, kind: str, keys) -> tuple[tuple[str, int, int], ...]:
        keys_tuple = tuple(keys)
        if self._is_kept():
            fam = _kept_family_for_kind(kind)
            rows = kept_files.row_versions(self.root, fam, [_to_kept_key(k) for k in keys_tuple])
            return tuple((_from_kept_key(k), rev, pend) for k, (_m, rev, pend) in rows.items())
        with self._read_connection() as db:
            db_id = _regular_identity(self.path)
            prog = int(self._get(db, f"progress_{kind}", "0") or "0")
            rows = self._page_entries(db, kind, keys_tuple)
        if db_id is not None and keys_tuple:
            debt_key = (_resolved_db_key(self.path), kind)
            with _INPROC_SCAN_CURSORS_LOCK:
                entry = _INPROC_PENDING_DEBT.get(debt_key)
                if entry is not None and entry[0] == db_id:
                    debt_map = entry[1]
                    for k in keys_tuple:
                        row = rows.get(k)
                        if (row is None or row[1] != 1) and debt_map.get(k, prog + 1) <= prog:
                            del debt_map[k]
                    if not debt_map:
                        _INPROC_PENDING_DEBT.pop(debt_key, None)
        return tuple((key, version, pending) for key, (version, pending, _stamp) in rows.items())

    def terminal_work_state(self) -> tuple[bool, int]:
        """同一只读快照分别读可运行投影及隔离数量。"""
        if self._is_kept():
            pending, quarantined = self._kept_pending_pair("terminal")
            return pending == 0, quarantined
        with sqlite_fd_sampling_slice(self.deadline), self._read_connection() as db:
            count = int(self._get(db, "quarantined_terminal", "0") or "0")
            return self._caught_up(db, "terminal"), count

    # LLM: 仅按严格递增keyset前向分页，不回绕；未知kind立即拒绝。
    # 函数用途: 取得至多128个处于隔离态的恢复键及其当前版本。
    def quarantined_page(self, kind: str, *, after: str = "", limit: int = 128) -> tuple[tuple[str, int], ...]:
        if kind not in {"terminal", "receipt"}:
            raise ValueError("invalid recovery projection kind")
        count = max(0, min(128, int(limit)))
        if self._is_kept():
            after_key = f"{after}.json" if after else ""
            rows = kept_files.pending_page(self.root, _kept_family_for_kind(kind), pending_state=2, after=after_key, limit=count)
            return tuple((_from_kept_key(k), ver) for k, _m, ver, _b in rows)
        with self._read_connection() as db:
            rows = db.execute(
                "SELECT request_id,version FROM entries WHERE kind=? AND pending=2 "
                "AND request_id>? ORDER BY request_id LIMIT ?",
                (kind, after, count),
            ).fetchall()
            return tuple((projection_key(key), version) for key, version in rows)

    # LLM: S4-5 空载证明：追平（发现页已到 EOF、无待核行）且目录当前戳与最近一次完整发现扫描起点的戳相同，即其后目录
    #   没有增删改名；隔离行等文件指纹变化才会被唤醒，不算到期。任一条件不满足都不是空载；只读快照，不登记、不改游标。
    # 函数用途: 判断本类恢复投影此刻是否无脏、无到期。
    def settled(self, kind: str, directory: Path) -> bool:
        if kind not in {"terminal", "receipt"}:
            raise ValueError("invalid recovery projection kind")
        if self._is_kept():
            return self._kept_pending_pair(kind)[0] == 0
        try:
            info = Path(directory).lstat()
        except FileNotFoundError:  # absent: directory missing means recovery cannot be proven settled
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        with self._read_connection() as db:
            db_id = _regular_identity(self.path)
            scan_after = float(self._get(db, f"scan_after_{kind}", "0") or 0)
            is_settled = self._caught_up(db, kind) and _discovery_covers(
                db_id, kind, self._get(db, f"directory_{kind}"), info,
            )
            if is_settled:
                self._note_inproc_clean(kind, db_id, scan_after=scan_after)
            return is_settled

    # LLM: 追平只表示当前已知pending为空且发现页已到EOF，不是业务全部成功的证明。
    # 函数用途: 返回本根本类发现与恢复队列的当前排空提示。
    def caught_up(self, kind: str) -> bool:
        if self._is_kept():
            return self._kept_pending_pair(kind)[0] == 0
        with self._read_connection() as db:
            return self._caught_up(db, kind)

    def _caught_up(self, db, kind: str) -> bool:
        if self._get(db, f"cookie_{kind}"):
            return False
        position = self._refresh_position(db, kind)
        if _has_active_inproc_scan_cursor(self.path, _regular_identity(self.path), kind, position[1:]):
            return False
        return db.execute("SELECT 1 FROM entries WHERE kind=? AND pending=1 LIMIT 1", (kind,)).fetchone() is None


# LLM: 只认识Gateway既有两种canonical布局；不追逐marker/答复/state等派生JSON，也不扩大原写者权限。
# 函数用途: 为原JSON writer登记一次可恢复的写前变更。
def record_canonical_change(path: Path, *, blocking: bool = True, deadline: float | None = None) -> None:
    path = Path(path)
    if path.suffix != ".json":
        return
    if path.parent.name == "input_receipts":
        root, kind = path.parent.parent, "receipt"
    elif path.parent.name == "terminal" and path.parent.parent.name == "requests":
        root, kind = path.parents[2], "terminal"
    else:
        return
    if not kept_files.is_enabled(root, scope="gateway"):
        RecoveryPendingIndex(root, blocking=blocking, deadline=deadline, _initial_change=(kind, path.stem))
    if kind == "terminal":
        with _INPROC_SCAN_CURSORS_LOCK:
            pub_state = _INPROC_TERMINAL_PUBLISHING.get((str(root), path.stem))
            if pub_state is not None:
                pub_state[1] = True
                return
    # S4-5：登记已提交，唤醒本进程对应维护车道（空载退避中也立即醒来）。
    for waker in _CHANGE_WAKERS.get((str(root), kind), ()):
        waker()
    for waker in _CHANGE_WAKERS.get((str(root), f"{kind}_target"), ()):
        waker(path.stem)
    if kind == "terminal":
        wake_terminal_waiters(root, path.stem)


# LLM: 停止车道等某条终态时登记在这里。旧布局写前就提示；记录在库里时只在最外层提交之后提示，投影和对账两条车道另有提交后的提示。
# 函数用途: 告诉等着这条终态的一方，它已经写下。
def wake_terminal_waiters(root: Path, request_id: str) -> None:
    for waker in _CHANGE_WAKERS.get((str(root), "terminal_waiter"), ()):
        waker(request_id)
