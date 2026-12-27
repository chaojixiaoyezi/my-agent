"""数据库代次门：连接持 SH 至物理关闭；恢复意图阻止新准入，EX 才证明排空。"""
from __future__ import annotations

import ctypes
import itertools
import json
import os
import sqlite3
import stat
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Callable
from contextlib import AbstractContextManager as ContextManager
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypeVar

from ..common import cache_freshness, json_io, step_looks
from ..common.nofollow_fs import NoFollowPathError
from ..io.sqlite_gauges import GaugeFeed
from ..observability import health_metrics

_STAT_BY_DIR_FD = os.stat in os.supports_dir_fd

T = TypeVar("T")
#: 旁边有这个名字的文件，说明有人发现库里有坏页，要求下次打开前先抢救。
SALVAGE_REQUEST_SUFFIX = ".salvage-request"
_EXCLUSIVE = ContextVar("runtime_database_exclusive", default=None)


class _ThreadConnections(threading.local):
    wakeup: SqliteWakeup | None = None


_CONNECTIONS = _ThreadConnections()
# 只有本进程发表或清理恢复意图时才换令牌。跨进程变化在下一次唤醒重新取样。
_INTENT_REVISION = object()
_HELD_CONNECTIONS = {}
# 与实际登记同锁增减，最后一次确认物理关闭时摘掉，不能为单库清退遍历所有用户。
_HELD_PATH_COUNTS: Counter[Path] = Counter()
# 本进程还开着连接的库：上次逐个看过旁边那几个名字时，文件夹的时间和代次锁是哪一个（见 _glance）。跟着最后一条连接一起摘掉。
_QUIET_FOLDERS: dict[Path, tuple[tuple, tuple[int, int]]] = {}
_HELD_FEED = GaugeFeed()
_HELD_LOCK = threading.Lock()
# 本进程正被某个线程独占的库 -> (进程号, 线程)：代次锁 EX 或换库门。代次锁只排除取了 SH 的连接，不取 SH 的短连接在
#   打开前查这张表；下一张是它们正在打开、还没进描述符表的条数。两张表都在 _HELD_LOCK 下改，两边至少一方看得见对方。
_EXCLUSIVE_PATHS: dict[Path, tuple[int, threading.Thread]] = {}
_UNGATED_OPENINGS: Counter[Path] = Counter()
# S3-11a：跨线程停放的受守护连接，键为 (库绝对路径, 是否只读, 开启方标签)，登记记录按归还顺序排列。
#   停放中的记录不属于任何线程（不在任何线程的 _CONNECTIONS 里），仍留在 _HELD_CONNECTIONS 里按闲置计入 /status。
_PARKED = OrderedDict()
# 库路径 → 最近一次因为答这个人而用到它的时刻；后台车道来看一眼不算。这个库的连接全关掉时一起删。
_SERVED_AT: dict[Path, float] = {}
# 仅活跃作用域持有引用，最后一个使用者离开时关闭该模式唯一的空闲读连接。
_READER_USERS = Counter()
_OPENING_READERS = Counter()
# 在同一把 _PARKED_LOCK 下维护“库路径 -> 分组键表”与“库路径 -> 精确停放连接数”，避免持全局锁线性扫描 _PARKED。
_PARKED_BY_PATH: dict[Path, dict[tuple, None]] = {}
_PARKED_PATH_COUNTS: dict[Path, int] = {}
# 维护轮转会移动整个栈。另按单条归还次序索引，避免每次缓存竞争都遍历所有停放库。
_PARKED_LRU = OrderedDict()
_PARKED_LOCK = threading.Lock()
# S3-11a：按库的停放代次；恢复退役该库时换新值。借出期间代次变了的连接归还时不再停放。
#   T4-02：新值取全进程单调序号（只在 _PARKED_LOCK 内取），退役后该库已无活连接登记时删掉表项，退役过的临时库
#   （如每线程临时库）不在表里常驻；删后再退役得到的是更大的新值，删表项之前打开的连接的代次不可能再与它相等。
_PARKED_EPOCHS = {}
_PARKED_EPOCH_SEQUENCE = itertools.count(1)
# S3-11a：物理关闭未确认的停放记录，保留强引用（SH 门与额度照旧占着），下一次退役该库时重试。
_UNCLOSED_PARKED = []
# 轮询未完成关闭的运行库连接时使用的起始位置。
_UNCLOSED_RETIREMENT_CURSOR = 0
# S3-11a：fork 前的停放栈；子进程只保留引用，不借出、不关闭（不调 SQLite C 接口，代次锁 flock 与父进程共享）。
_INHERITED_PARKED = []
# 每个库最多停放的空闲受守护连接条数（各开启方合计）。
SQLITE_PARKED_PER_DB_COUNT = 3
#: 同一个人的运行库连接停放时共用的标签：谁留下的，别的线程都能接着用。
RUNTIME_PARKED_TAG = "runtime_db"


def _parked_push_locked(key: tuple, record: dict) -> None:
    db_path = key[0]
    _PARKED.setdefault(key, []).append(record)
    _PARKED_LRU[id(record)] = record
    _PARKED_BY_PATH.setdefault(db_path, {})[key] = None
    _PARKED_PATH_COUNTS[db_path] = _PARKED_PATH_COUNTS.get(db_path, 0) + 1


def _parked_pop_locked(key: tuple, index: int = -1):
    stack = _PARKED.get(key)
    if not stack:
        return None
    record = stack.pop(index)
    del _PARKED_LRU[id(record)]
    db_path = key[0]
    if not stack:
        del _PARKED[key]
        keys_for_path = _PARKED_BY_PATH[db_path]
        del keys_for_path[key]
        if not keys_for_path:
            del _PARKED_BY_PATH[db_path]
    remaining = _PARKED_PATH_COUNTS[db_path] - 1
    if remaining > 0:
        _PARKED_PATH_COUNTS[db_path] = remaining
    else:
        del _PARKED_PATH_COUNTS[db_path]
    return record


def _parked_pop_path_locked(path: Path) -> list:
    if path not in _PARKED_BY_PATH:
        return []
    keys = tuple(_PARKED_BY_PATH.pop(path))
    del _PARKED_PATH_COUNTS[path]
    records = []
    for key in keys:
        stack = _PARKED.pop(key)
        for record in stack:
            del _PARKED_LRU[id(record)]
        records.extend(stack)
    return records


# LLM: fork 回调里不调 SQLite C 接口、不关任何 FD；继承的停放栈只留引用（S3-11a）。
# 函数用途: 子进程重置登记锁并换一个空的停放栈。
def _after_fork():
    global _HELD_FEED, _HELD_LOCK, _PARKED, _PARKED_BY_PATH, _PARKED_PATH_COUNTS
    global _PARKED_LRU, _PARKED_LOCK, _UNCLOSED_PARKED, _UNCLOSED_RETIREMENT_CURSOR
    global _EXCLUSIVE_PATHS, _UNGATED_OPENINGS, _READER_USERS, _OPENING_READERS
    global _HELD_PATH_COUNTS, _PARKED_EPOCHS, _QUIET_FOLDERS, _SERVED_AT
    _HELD_LOCK = threading.Lock()
    _HELD_PATH_COUNTS, _PARKED_EPOCHS, _QUIET_FOLDERS, _SERVED_AT = Counter(), {}, {}, {}
    _HELD_FEED = GaugeFeed()
    _EXCLUSIVE_PATHS, _UNGATED_OPENINGS, _READER_USERS = {}, Counter(), Counter()
    _OPENING_READERS = Counter()
    _CONNECTIONS.wakeup = None
    _INHERITED_PARKED.extend((_PARKED, _UNCLOSED_PARKED))
    _PARKED, _PARKED_LRU, _UNCLOSED_PARKED = OrderedDict(), OrderedDict(), []
    _PARKED_BY_PATH, _PARKED_PATH_COUNTS = {}, {}
    _UNCLOSED_RETIREMENT_CURSOR = 0
    _PARKED_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


class RuntimeDatabaseDeferred(sqlite3.OperationalError):
    """可由原请求/维护入口重试的资源事实，不代表损坏或已静止。"""
    sqlite_errorcode = sqlite3.SQLITE_BUSY
    sqlite_errorname = "SQLITE_BUSY"
    status = "deferred"
    code = "RUNTIME_DB_RECOVERY_DEFERRED"
    error_code = "RUNTIME_DB_RECOVERY_DEFERRED"

    def __init__(self, reason, *, effect_scope="runtime_database", effect_outcome="unknown", retryable=None):
        self.reason = reason
        self.effect_scope = effect_scope
        self.effect_outcome = effect_outcome
        self.retryable = self.status == "deferred" and (
            reason not in {"physical_close_unconfirmed", "generation_lock_unavailable",
                           "connection_generation_conflict", "recovery_intent_requires_original_controller"}
            if retryable is None else retryable
        )
        self.error_code = self.code
        super().__init__(self.code + ": " + reason)


class SQLiteWriteAdmissionDeferred(RuntimeDatabaseDeferred):
    """队列登记时只需原因，等到实际超时才构造拒绝。"""
    reason = "sqlite_write_busy"

    def __init__(self):
        super().__init__(self.reason, effect_outcome="not_started")


class RuntimeDatabaseRecoveryRequired(RuntimeDatabaseDeferred):
    """自动抢救无法安全完成的数据库恢复需求，须保留备份并离线恢复。"""
    sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    sqlite_errorname = "SQLITE_CORRUPT"
    status = "requires_recovery"
    code = "RUNTIME_DB_RECOVERY_REQUIRED"
    error_code = "RUNTIME_DB_RECOVERY_REQUIRED"


# 效果后结算（工具操作账本 finish）遇到“连接准入被拒、事务从未开始”时的有界重试总预算（秒）：远小于执行锁租约 EXEC_LOCK_LEASE_SECONDS，
# 到期仍按原规则记 UNKNOWN。2026-11-27 60 路压测：runtime.db 单库连接满载，已完成的写入在结算时被拒而记成未知。
SETTLE_ADMISSION_RETRY_BUDGET_SECONDS = 5.0
# 单次 SQLite 写尝试的忙等上限（毫秒）：用短忙等+有界抖动退避替代 30s 单体阻塞，避免长持写等待卡死并发池与锁。
RUNTIME_WRITE_BUSY_TIMEOUT_MS = 2500
# 提交前瞬态 SQLITE_BUSY / 准入延后的抖动退避重试总预算（秒）：retry_transient_sqlite_busy 未显式给预算时用它。
RUNTIME_WRITE_RETRY_BUDGET_SECONDS = 10.0
# 工具操作账本结算写事务的单次忙等上限（毫秒）：结算走短忙等，不再卡 30s 单体 busy_timeout。
SETTLE_BUSY_TIMEOUT_MS = 2500
# 结算失败后补记失败标记的单次忙等上限（毫秒）；原故障本身是忙等/锁冲突时再收紧到 500ms。
SETTLE_FAILURE_MARK_BUSY_TIMEOUT_MS = 1500


# 模型准入单次 SQLite 读取等待上限，重试总时长另受本轮剩余预算限制。
_MODEL_FENCE_BUSY_TIMEOUT_MS = 250
# 只在模型准入短读期间限制新开连接和停放连接的等待，归还后恢复原预算。
_MODEL_READ_DEADLINE = ContextVar("model_read_deadline", default=None)


@contextmanager
def model_read_budget(deadline: float):
    token = _MODEL_READ_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _MODEL_READ_DEADLINE.reset(token)


def model_read_timeout_ms() -> int | None:
    deadline = _MODEL_READ_DEADLINE.get()
    if deadline is None:
        return None
    return min(_MODEL_FENCE_BUSY_TIMEOUT_MS, max(0, int((deadline - time.monotonic()) * 1000)))


# 函数用途: 在当前写尝试期间把连接的 busy_timeout 收窄到指定毫秒数，并在安全归还前恢复原值。
@contextmanager
def sqlite_attempt_busy_timeout(conn: Any, timeout_ms: int):
    target_ms = max(0, int(timeout_ms))
    previous = None
    try:
        row = conn.execute("PRAGMA busy_timeout").fetchone()
        if row is not None:
            previous = int(row[0])
    except Exception:
        yield
        return
    effective = min(previous, target_ms) if previous is not None else target_ms
    if previous is not None and effective == previous:
        yield
        return
    conn.execute(f"PRAGMA busy_timeout={effective}")
    try:
        yield
    finally:
        if previous is not None:
            try:
                conn.execute(f"PRAGMA busy_timeout={previous}")
            except Exception:
                pass


# SQLite 自己等锁越等越懒：等过两百多毫秒，就改成每 100 毫秒才看一眼。几十个人轮着写同一个库时，两笔之间的空当不到 0.1 毫秒，
#   老等的人反而总赶不上，等满时限就报“库被锁”。拆成短轮以后，每毫秒看一眼，轮完接着看。
# measured: 2026-12-24 24 核上两个进程 24 + 4 条线程抢着写、每笔占 1 毫秒：每轮 20 毫秒时最久等 751 毫秒，2 毫秒时最久 80 毫秒，用的 CPU 一样（1.5 核）
_WRITE_TURN_ROUND_MILLISECONDS = 2


# LLM: 没拿到写权的 BEGIN IMMEDIATE 什么都没开始，再来一次是安全的。
# 函数用途: 开始一笔写。写权在别人手里就接着排，等到 deadline（不给就是这条连接自己定的 busy_timeout 那么久），到点原样报 SQLITE_BUSY。
def begin_immediate(conn: Any, deadline: float | None = None) -> Any:
    patience_ms = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    deadline = time.monotonic() + patience_ms / 1000 if deadline is None else deadline
    short = patience_ms > _WRITE_TURN_ROUND_MILLISECONDS
    if short:
        conn.execute(f"PRAGMA busy_timeout={_WRITE_TURN_ROUND_MILLISECONDS}")
    try:
        while True:  # measured: 每轮由 SQLite 在 2 毫秒内看三眼，总时长由上面的 deadline 管
            try:
                return conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    raise
    finally:
        if short:
            conn.execute(f"PRAGMA busy_timeout={patience_ms}")


# 函数用途: 判断异常是否属于事务提交前可安全退避重试的瞬态 SQLite 忙等或准入延后。
def is_transient_sqlite_busy_error(exc: BaseException) -> bool:
    from ..common.cancellation import cancellation_requested
    from ..concurrency.interrupt import is_interrupted

    if cancellation_requested() or is_interrupted():
        return False
    if getattr(exc, "_busy_retry_exhausted", False):
        return False
    if isinstance(exc, RuntimeDatabaseDeferred):
        return (
            exc.status == "deferred"
            and exc.retryable is True
            and exc.effect_outcome == "not_started"
            and getattr(exc, "admission_wait", "") != "skipped_in_transaction"
        )
    if isinstance(exc, sqlite3.OperationalError):
        return (
            _runtime_sqlite_error_details(exc).get("category") == "busy"
            and not getattr(exc, "_after_commit", False)
        )
    return False


# 函数用途: 在有界预算内对提交前瞬态 SQLITE_BUSY / 准入延后执行带抖动的指数退避重试。
def retry_transient_sqlite_busy(
    operation: Callable[[], T],
    *,
    budget_seconds: float | None = None,
    base_delay: float = 0.15,
    max_delay: float = 1.5,
    max_attempts: int = 8,
) -> T:
    from ..concurrency.retry import jittered_backoff

    budget = RUNTIME_WRITE_RETRY_BUDGET_SECONDS if budget_seconds is None else max(0.0, float(budget_seconds))
    deadline = time.monotonic() + budget
    attempt = 0
    while True:
        try:
            return operation()
        except Exception as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or attempt >= max_attempts or not is_transient_sqlite_busy_error(exc):
                if is_transient_sqlite_busy_error(exc):
                    try:
                        exc._busy_retry_exhausted = True
                    except Exception:
                        pass
                raise
            attempt += 1
            delay = jittered_backoff(min(attempt, 20), base_delay=base_delay, max_delay=max_delay)
            time.sleep(min(remaining, delay))
            if deadline - time.monotonic() <= 0 or not is_transient_sqlite_busy_error(exc):
                if is_transient_sqlite_busy_error(exc):
                    try:
                        exc._busy_retry_exhausted = True
                    except Exception:
                        pass
                raise


# LLM: 只重试“连接准入被拒、事务从未开始”的 RuntimeDatabaseDeferred（effect_outcome=not_started、仍是 deferred 且
#   retryable）或提交前瞬态 SQLITE_BUSY：本线程持有事务时（admission_wait=skipped_in_transaction）等待只会拖住别人，
#   不重试；取消或中断时立即放弃，交回原 UNKNOWN 收口。其它异常（冲突、结构损坏、真实写失败）原样上抛，语义不变。
# 函数用途: 判断一次结算持久化失败是否属于可安全重放的准入延后或瞬态忙等。
# LLM: 退避沿 concurrency.retry.jittered_backoff，基数取连接池自身的准入等待上限 SQLITE_POOLED_CAPACITY_WAIT_SECONDS
#   （每次重试仍先走池的“回收 + 有界 FIFO 等待”），抖动错开同秒重试；总时长不超过 SETTLE_ADMISSION_RETRY_BUDGET_SECONDS，
#   到期把最后一次延后原样上抛。醒来后按退避前同一口径复核期限与取消/中断：退避期间到来的停止不能再换来一次重放。
# 函数用途: 在有界预算内重放效果后结算的持久化，返回 persist 的结果。
_SETTLEMENT_DEADLINE: ContextVar[float | None] = ContextVar("settlement_deadline", default=None)


def settlement_deadline() -> float | None:
    return _SETTLEMENT_DEADLINE.get()


def _call_with_settlement_deadline(persist: Callable[[], T], deadline: float) -> T:
    token = _SETTLEMENT_DEADLINE.set(deadline)
    try:
        return persist()
    finally:
        _SETTLEMENT_DEADLINE.reset(token)


def retry_settlement_admission(persist: Callable[[], T]) -> T:
    from ..concurrency.retry import jittered_backoff
    from ..io.sqlite_pool import SQLITE_POOLED_CAPACITY_WAIT_SECONDS

    existing = _SETTLEMENT_DEADLINE.get()
    deadline = time.monotonic() + SETTLE_ADMISSION_RETRY_BUDGET_SECONDS
    if existing is not None:
        deadline = min(deadline, existing)
    attempt = 0
    while True:
        try:
            return _call_with_settlement_deadline(persist, deadline)
        except Exception as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not is_transient_sqlite_busy_error(exc):
                raise
            attempt += 1
            time.sleep(min(remaining, jittered_backoff(attempt, base_delay=SQLITE_POOLED_CAPACITY_WAIT_SECONDS,
                                                       max_delay=SETTLE_ADMISSION_RETRY_BUDGET_SECONDS)))
            if deadline - time.monotonic() <= 0 or not is_transient_sqlite_busy_error(exc):
                raise


def is_retryable_projection_read(error: BaseException) -> bool:
    """只允许推迟异常明确证明未开始的读阶段。"""
    from ..io.readonly_sqlite import ProjectionReadUnavailableError

    return (
        isinstance(error, (ProjectionReadUnavailableError, RuntimeDatabaseDeferred))
        and error.retryable
        and error.effect_scope == "projection_read"
        and error.effect_outcome == "not_started"
        and classify_sqlite_operational_error(error) != "integrity_review"
    )


def _runtime_sqlite_error_details(error: BaseException) -> dict[str, object]:
    from ..io.readonly_sqlite import ProjectionReadUnavailableError
    from ..io.sqlite_connection import sqlite_error_details

    if isinstance(error, ProjectionReadUnavailableError) and isinstance(error.__cause__, sqlite3.Error):
        error = error.__cause__
    return sqlite_error_details(error)


def _sqlite_operational_classification(
    details: object,
) -> Literal["integrity_review", "bounded_backoff", "uncertain"]:
    if isinstance(details, dict):
        code = details.get("sqlite_primary_code")
        cleanup = details.get("cleanup_error")
        secondary = cleanup.get("sqlite_primary_code") if isinstance(cleanup, dict) else None
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB) or secondary in (
            sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB,
        ):
            return "integrity_review"
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return "bounded_backoff"
    return "uncertain"


def classify_sqlite_operational_error(
    exc: BaseException,
) -> Literal["integrity_review", "bounded_backoff", "uncertain"]:
    """只根据 SQLite 主结果码分类，恢复报告的 status 由原状态机决定。"""
    if isinstance(exc, RuntimeDatabaseDeferred) and hasattr(exc, "runtime_db_recovery"):
        return _sqlite_operational_classification(exc.runtime_db_recovery.get("error"))
    classification = _sqlite_operational_classification(_runtime_sqlite_error_details(exc))
    cause = exc.__cause__
    if (isinstance(exc, RuntimeDatabaseDeferred) and isinstance(cause, sqlite3.Error)
            and _sqlite_operational_classification(_runtime_sqlite_error_details(cause)) == "integrity_review"):
        return "integrity_review"
    if isinstance(exc, RuntimeDatabaseDeferred) and not exc.retryable and classification == "bounded_backoff":
        return "uncertain"
    return classification


def runtime_db_recovery_error(report: dict) -> RuntimeDatabaseDeferred:
    """按恢复报告状态构造可重试延迟异常或不可自动恢复的结构性异常。"""
    status = str(report.get("status") or "")
    exc_cls = (
        RuntimeDatabaseRecoveryRequired
        if status == "requires_recovery"
        else RuntimeDatabaseDeferred
    )
    err_info = report.get("error")
    err_type = err_info.get("type") if isinstance(err_info, dict) else None
    reason = str(report.get("reason") or err_type or status or "requires_recovery")
    error = exc_cls(reason)
    error.runtime_db_recovery = report
    error.sqlite_operational_classification = classify_sqlite_operational_error(error)
    return error


def _path(path):
    return Path(os.path.abspath(path))


def _intent_path(path):
    return _path(path).with_name(Path(path).name + ".recovery-intent.json")


class DatabaseGlance(NamedTuple):
    """一个库此刻的样子：库文件（没有是 None）、代次锁是哪一个、旁边有没有人要求恢复（intent）、要求抢救（salvage）。"""

    file: os.stat_result | None
    lock: tuple[int, int] | None
    intent: bool
    salvage: bool

    @property
    def facts(self) -> tuple[tuple[int, int], tuple[int, int]] | None:
        """停放连接认的身份：库文件和代次锁。库文件变成链接、多了第二个名字，都当作换了库。"""
        info = self.file
        if info is None or self.lock is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        return (info.st_dev, info.st_ino), self.lock


class SqliteWakeup:
    """一次唤醒（一次请求、车道一拍、一步）。这期间同一个库文件只看一眼，再看就用这一眼的结果：

    checked 是核对过没被换掉、文件头完好的库；glances 是库文件和它旁边那几个名字；stamps 是库文件和日志的大小、时间。
    等模型、等工具之前全部忘掉，等回来重新看。普通小文件的那一份在 common/step_looks，同时开始、同时忘掉。
    """

    __slots__ = ("checked", "glances", "stamps")

    def __init__(self):
        self.checked, self.glances, self.stamps = set(), {}, {}

    def forget(self):
        self.checked.clear()
        self.glances.clear()
        self.stamps.clear()
        step_looks.forget_all()


@contextmanager
def sqlite_wakeup(enabled=True):
    """同一线程的一次请求、车道拍或步骤共享无意图的观测。嵌套不延长寿命。"""
    outer = _CONNECTIONS.wakeup
    if os.name != "posix" or (enabled and outer is not None):
        yield
        return
    _CONNECTIONS.wakeup = SqliteWakeup() if enabled else None
    try:
        with step_looks.one_step(enabled):
            yield
    finally:
        _CONNECTIONS.wakeup = outer


def current_sqlite_wakeup():
    return _CONNECTIONS.wakeup


# LLM: 借一条停放的连接之前要知道四件事：库文件是不是原来那个，代次锁是不是原来那个，有没有人要求恢复，有没有人要求抢救。
#   后三件都是同一个文件夹里的名字：新建、删掉、换掉任何一个名字，文件夹的时间一定变。所以先看文件夹；时间和上次逐个看过时一样、
#   而且那时已经放稳（超过文件系统时间刻度，见 cache_freshness），就沿用上次的结论，不再一个个看。库文件自己每次都看，
#   它变成链接、多出第二个名字，文件夹看不出来。
# 函数用途: 看一个库一眼，把结果留给同一步里的下一次。
def _glance(path: Path) -> DatabaseGlance:
    revision = _INTENT_REVISION
    glance = _look_at_database(path)
    if _CONNECTIONS.wakeup is not None and _EXCLUSIVE.get() is None:
        _CONNECTIONS.wakeup.glances[path] = (revision, glance)
    return glance


# 函数用途: 这一步里已经看过的那一眼；没看过，或者本进程之后发表、清掉过恢复意图，返回 None。
def _seen_glance(path: Path) -> DatabaseGlance | None:
    if _CONNECTIONS.wakeup is None or _EXCLUSIVE.get() is not None:
        return None
    seen = _CONNECTIONS.wakeup.glances.get(path)
    return seen[1] if seen is not None and seen[0] is _INTENT_REVISION else None


# LLM: 只沿用“一切正常”的结论。有人要求恢复或抢救、库或代次锁还不在，都可能就在这一步里变好，每次重新看。
# 函数用途: 这个库文件和代次锁的身份，供停放的连接借出、归还时核对；不再是普通单链接文件返回 None。
def database_facts(path) -> tuple[tuple[int, int], tuple[int, int]] | None:
    path = _path(path)
    seen = _seen_glance(path)
    return seen.facts if seen is not None and seen.facts is not None else _glance(path).facts


# 函数用途: 是否有人在库旁边留了话，要求下次打开前先抢救坏页。
def runtime_db_salvage_requested(path) -> bool:
    path = _path(path)
    seen = _seen_glance(path)
    return (_glance(path) if seen is None or seen.salvage else seen).salvage


# 函数用途: 这个库的主文件此刻的元数据；这一步里看过就不再看。
def database_file(path) -> os.stat_result | None:
    path = _path(path)
    seen = _seen_glance(path)
    return seen.file if seen is not None and seen.file is not None else _glance(path).file


def _look_at_database(path: Path) -> DatabaseGlance:
    try:
        folder = os.stat(path.parent)
    except OSError:  # keep: 文件夹看不到时下面逐个看，真正的错误由打开库的那一步报出来
        folder = None
    file = _lstat_or_none(path)
    if folder is not None:
        stamp = folder.st_dev, folder.st_ino, folder.st_mtime_ns, folder.st_ctime_ns
        quiet = _QUIET_FOLDERS.get(path)
        if quiet is not None and quiet[0] == stamp:
            return DatabaseGlance(file, quiet[1], intent=False, salvage=False)
    guard = _lstat_or_none(path.with_name(path.name + ".generation.lock"))
    lock = None if guard is None else (guard.st_dev, guard.st_ino)
    intent, salvage = os.path.lexists(_intent_path(path)), os.path.lexists(f"{path}{SALVAGE_REQUEST_SUFFIX}")
    if (folder is not None and lock is not None and not intent and not salvage and path in _HELD_PATH_COUNTS
            and cache_freshness.cache_entry_trustworthy(max(folder.st_mtime_ns, folder.st_ctime_ns))):
        _QUIET_FOLDERS[path] = (stamp, lock)
    return DatabaseGlance(file, lock, intent=intent, salvage=salvage)


def _lstat_or_none(path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:  # keep: 看不到就当作换了库，旧连接作废，重新打开时会报出真正的错误
        return None


# 函数用途: 就要物理打开这个库：这一步里先前看过的不算数，重新看。
def look_again_before_open(path) -> None:
    if _CONNECTIONS.wakeup is not None:
        _CONNECTIONS.wakeup.glances.pop(_path(path), None)


def runtime_db_recovery_pending(path, *, parent_fd: int | None = None):
    if parent_fd is not None or _CONNECTIONS.wakeup is None or _EXCLUSIVE.get() is not None:
        return _intent_present(path, parent_fd)
    path = path if isinstance(path, Path) and path.is_absolute() else _path(path)
    seen = _seen_glance(path)
    return (_glance(path) if seen is None or seen.intent else seen).intent


def _intent_present(path, parent_fd):
    if parent_fd is not None and _STAT_BY_DIR_FD:
        try:
            os.stat(Path(path).name + ".recovery-intent.json", dir_fd=parent_fd, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            pass
    return os.path.lexists(_intent_path(path))


def runtime_db_exclusive_owned(path):
    active = _EXCLUSIVE.get()
    return bool(active is not None and active[3] and tuple(active[:2]) ==
                (_path(path), (os.getpid(), threading.current_thread())))


# LLM: 独占方接着会用普通描述符读、搬走或替换库文件。同进程里任何新连接都会从它手里拿走 SQLite 锁，它关描述符又会把
#   那条连接的锁一起放掉，所以独占期间别的线程不经代次门的打开一律推迟。同一线程嵌套（EX 里再进换库门）由最外层注销。
# 函数用途: 登记当前线程独占一个库。
@contextmanager
def ungated_openings_refused(path):
    path, owner = _path(path), (os.getpid(), threading.current_thread())
    with _HELD_LOCK:
        holder = _EXCLUSIVE_PATHS.setdefault(path, owner)
        outermost = holder is owner
    if holder != owner:
        raise RuntimeDatabaseDeferred("generation_busy")
    try:
        yield
    finally:
        if outermost:
            with _HELD_LOCK:
                _EXCLUSIVE_PATHS.pop(path, None)


# LLM: 只包物理打开这一步：打开后连接已在本进程描述符表里，换库门按 inode 看得见它。
# 函数用途: 不经代次门打开一条连接；别的线程正独占这个库时推迟，由调用方按库忙处理。
@contextmanager
def ungated_opening(path):
    path, owner = _path(path), (os.getpid(), threading.current_thread())
    with _HELD_LOCK:
        refused = _EXCLUSIVE_PATHS.get(path, owner) != owner
        if not refused:
            _UNGATED_OPENINGS[path] += 1
    if refused:
        raise RuntimeDatabaseDeferred("generation_busy", effect_scope="database_connection_admission",
                                      effect_outcome="not_started")
    try:
        yield
    finally:
        with _HELD_LOCK:
            _UNGATED_OPENINGS[path] -= 1
            if not _UNGATED_OPENINGS[path]:
                del _UNGATED_OPENINGS[path]


# 函数用途: 这个库是否有不经代次门的连接正在打开。
def ungated_opening_in_progress(path) -> bool:
    with _HELD_LOCK:
        return _path(path) in _UNGATED_OPENINGS


def request_runtime_db_recovery(path, *, reason=None):
    """意图跨进程持久保留；失败的 EX 不清除它，也不借 TTL 推断执行体死亡。"""
    global _INTENT_REVISION
    intent = _intent_path(path)
    try:
        with json_io.locked_json_path(intent, blocking=False):
            if not os.path.lexists(intent):
                payload = {'schema': 'runtime_db_recovery_intent.v1'}
                if reason is not None:
                    payload['reason'] = reason
                json_io.write_private_json_file_atomic_unlocked(intent, payload)
    except BlockingIOError as error:
        raise RuntimeDatabaseDeferred("recovery_intent_busy") from error
    finally:
        # 原子替换后的同步失败也可能已发表，不能让先前的无意图观测继续生效。
        _INTENT_REVISION = object()


def runtime_db_recovery_requested_for(path, reason: str) -> bool:
    """恢复意图是否正是为 reason 签发的；没写原因、读不出或不是本格式的意图都不算。"""
    from ..common.nofollow_fs import read_bytes_beneath

    intent = _intent_path(path)
    try:
        raw = read_bytes_beneath(intent.parent, (intent.name,), max_bytes=8192)
        row = json.loads(raw) if raw is not None else None
    except (OSError, ValueError, TypeError):
        return False
    return (isinstance(row, dict) and row.get('schema') == 'runtime_db_recovery_intent.v1'
            and row.get('reason') == reason)


def runtime_db_corruption_recovery_pending(path):
    """只有结构异常签发的意图可被写入口自动消费；显式排空与旧未知意图仍须原控制者完成。"""
    return runtime_db_recovery_requested_for(path, 'sqlite_structural_error')


class _WindowsOverlapped(ctypes.Structure):
    """保留 Win32 指针宽度与双 DWORD 偏移；每次锁请求单独归零。"""

    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("Offset", ctypes.c_uint32), ("OffsetHigh", ctypes.c_uint32),
                ("hEvent", ctypes.c_void_p)]


def _lock_windows_generation(descriptor, *, exclusive, blocking):
    """原字节区间提供真正的 SH/EX，避免独立连接句柄互相排斥。"""
    if os.name != "nt" or json_io.msvcrt is None or not hasattr(ctypes, "windll"):
        json_io._flock_descriptor(descriptor, blocking=blocking)
        return
    lock_file = ctypes.windll.kernel32.LockFileEx
    lock_file.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                          ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(_WindowsOverlapped))
    lock_file.restype = ctypes.c_int
    overlapped = _WindowsOverlapped()
    flags = (0x2 if exclusive else 0x0) | (0x0 if blocking else 0x1)
    if not lock_file(json_io.msvcrt.get_osfhandle(descriptor), flags, 0, 1, 0, ctypes.byref(overlapped)):
        error = ctypes.GetLastError()
        if error in {33, 5, 32}:
            raise BlockingIOError(error, "数据库代次锁繁忙")
        raise ctypes.WinError(error)


# LLM: consume_intent 只给自动恢复用：它不签发意图，却消费结构异常签发的那份；EX 内成功完成才在仍持锁时删除，
#   失败、延期或抛出时意图原样保留，交原控制者或下次自动恢复。
@contextmanager
def runtime_db_generation_guard(
    path: Path, *, exclusive: bool = False, blocking: bool = False, create_intent: bool = True,
    readonly_parent_fd: int | None = None, readonly_existing: bool = False, consume_intent: bool = False,
    readonly_deadline: float | None = None,
) -> ContextManager[int]:
    """锁侧车永不换 inode；各平台以 SH 保连接、EX 证明恢复前已排空。"""
    path = _path(path)
    owner = (os.getpid(), threading.current_thread())
    active = _EXCLUSIVE.get()
    if not exclusive and runtime_db_exclusive_owned(path):
        # 同一 EX 内的 salvage 子连接仍持有同一 open-file-description，外层退出也不能提前解锁。
        descriptor = os.dup(active[2])
        try:
            yield descriptor
        finally:
            os.close(descriptor)
        return
    # 直接打开可能没有上层作用域准入，或刚在额度账本里排过队。
    look_again_before_open(path)
    if exclusive:
        if create_intent:
            request_runtime_db_recovery(path)
        retire_idle_runtime_connections(path)
    elif runtime_db_recovery_pending(path, parent_fd=readonly_parent_fd):
        raise RuntimeDatabaseDeferred("recovery_pending")
    lock = path.with_name(path.name + ".generation.lock")
    if json_io.fcntl is None and json_io.msvcrt is None:
        raise RuntimeDatabaseDeferred("generation_lock_unavailable")
    handle = json_io.path_thread_lock(lock)
    descriptor = None
    state, token, completed = None, None, False
    try:
        # 同进程同时建连不是代次冲突。限时投影读只等到原截止点，不把本地等待误报为 generation_busy。
        if readonly_existing and readonly_deadline is not None:
            # 等待预算和取锁后 check_io_deadline 的复核必须使用同一投影 I/O 时钟。
            remaining = max(0.0, readonly_deadline - json_io.time.monotonic())
            if not remaining or not handle.lock.acquire(timeout=min(remaining, threading.TIMEOUT_MAX)):
                raise BlockingIOError("projection read deadline expired waiting for generation mutex")
        else:
            handle.lock.acquire()
        try:
            if readonly_existing:
                json_io.check_io_deadline(readonly_deadline)
                # 只借已有门。只读路径不创建锁、不修权限，POSIX 从原受信父 FD 打开。
                target = lock if readonly_parent_fd is None else lock.name
                options = {} if readonly_parent_fd is None else {"dir_fd": readonly_parent_fd}
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                try:
                    before = os.stat(target, follow_symlinks=False, **options)
                except FileNotFoundError as error:
                    raise RuntimeDatabaseDeferred("generation_lock_changed") from error
                if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode) or int(before.st_nlink) != 1:
                    raise NoFollowPathError("managed file is not a regular file")
                try:
                    descriptor = os.open(target, flags, **options)
                except FileNotFoundError as error:
                    raise RuntimeDatabaseDeferred("generation_lock_changed") from error
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or int(info.st_nlink) != 1 or (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino):
                    os.close(descriptor)
                    descriptor = None
                    raise RuntimeDatabaseDeferred("generation_lock_changed")
                if os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
                    raise PermissionError("projection generation lock is not private")
            else:
                descriptor = json_io._open_private_lock_descriptor(lock)
            try:
                if json_io.fcntl is not None:
                    mode = json_io.fcntl.LOCK_EX if exclusive else json_io.fcntl.LOCK_SH
                    json_io.fcntl.flock(descriptor, mode | (0 if blocking else json_io.fcntl.LOCK_NB))
                else:
                    _lock_windows_generation(descriptor, exclusive=exclusive, blocking=blocking)
            except BlockingIOError as error:
                raise RuntimeDatabaseDeferred("generation_busy") from error
        finally:
            handle.lock.release()
        if not json_io._descriptor_matches_lock_path(descriptor, lock, directory_fd=readonly_parent_fd):
            raise RuntimeDatabaseDeferred("generation_lock_changed")
        if exclusive:
            state = [path, owner, descriptor, True]
            token = _EXCLUSIVE.set(state)
        elif runtime_db_recovery_pending(path, parent_fd=readonly_parent_fd):
            raise RuntimeDatabaseDeferred("recovery_pending")
        with ungated_openings_refused(path) if exclusive else nullcontext():
            yield descriptor
        completed = True
    finally:
        if token is not None:
            state[3] = False
            _EXCLUSIVE.reset(token)
        try:
            if exclusive and completed and (create_intent or consume_intent):
                intent = _intent_path(path)
                with json_io.locked_json_path(intent, blocking=False):
                    intent.unlink(missing_ok=True)
        finally:
            if descriptor is not None:
                # 不用 LOCK_UN：fork 或 EX 内子连接仍可能合法持有同一 OFD。
                os.close(descriptor)


def _records():
    if not hasattr(_CONNECTIONS, "by_id"):
        _CONNECTIONS.by_id, _CONNECTIONS.by_path = {}, {}
    return _CONNECTIONS.by_id, _CONNECTIONS.by_path


def guarded_runtime_connect(
    path, connect, *, readonly_parent_fd=None, readonly_reservation=None, generation_present=True,
    admission_wait_seconds=None, readonly_deadline: float | None = None, database_deadline: float | None = None,
):
    """在打开代次门和物理库前预约，并随原连接关闭证明归还。

    S3-4：普通车道容量不足时在取代次门之前有界等待（默认上限 SQLITE_POOLED_CAPACITY_WAIT_SECONDS）；
    database_deadline 只供有进展的单库排队使用。admission_wait_seconds=0 仍立即判定。
    """
    from ..io.sqlite_pool import reserve_sqlite_connection_waiting

    readonly = readonly_reservation is not None
    if not generation_present and not readonly:
        raise ValueError("only an existing read-only projection may lack a generation sidecar")
    capacity = readonly_reservation() if readonly else reserve_sqlite_connection_waiting(
        _path(path), wait_seconds=admission_wait_seconds, database_deadline=database_deadline,
    )
    try:
        guard = (runtime_db_generation_guard(
            path, readonly_parent_fd=readonly_parent_fd, readonly_existing=readonly,
            readonly_deadline=readonly_deadline,
        ) if generation_present else nullcontext())
        descriptor = guard.__enter__()
    except BaseException:
        capacity.release()
        raise
    try:
        # 没有代次锁侧车的库取不到 SH，打开这一步同样要避开独占方。
        with nullcontext() if generation_present else ungated_opening(path):
            conn = connect()
    except BaseException as error:
        unclosed = getattr(error, 'sqlite_unclosed_factory_connection', None)
        if isinstance(unclosed, sqlite3.Connection):
            try:
                sqlite3.Connection.in_transaction.__get__(unclosed)
            except sqlite3.ProgrammingError:
                pass  # close 在 C 层成功后抛错，允许结束本次 SH 和预约。
            else:
                capacity.opened()
                try:
                    _register_runtime_connection(path, unclosed, guard, capacity, idle=True, readonly=readonly)
                except RuntimeDatabaseDeferred as conflict:
                    error.sqlite_guard_error = conflict
                raise
        try:
            guard.__exit__(None, None, None)
        finally:
            capacity.release()
        raise
    capacity.opened()
    if readonly and readonly_parent_fd is not None:
        conn._generation_fd = descriptor
    return _register_runtime_connection(path, conn, guard, capacity, readonly=readonly)


def _note_held_locked(record):
    _HELD_FEED.set(id(record["conn"]), (record["path"], not record["idle"], False, record.get("leased_since")))


def _register_runtime_connection(path, conn, guard, capacity, *, idle=False, readonly=False):
    """工厂成功与初始化关闭失败共用同一物理寿命登记。"""
    by_id, by_path = _records()
    existing = by_id.get(id(conn))
    if existing is not None:
        try:
            guard.__exit__(None, None, None)
        finally:
            capacity.release()
        if existing["path"] != _path(path) or existing["pid"] != os.getpid():
            raise RuntimeDatabaseDeferred("connection_generation_conflict")
        return conn
    record = dict(conn=conn, path=_path(path), guard=guard, pid=os.getpid(),
                  thread=threading.current_thread(), idle=idle, detach=None, capacity=capacity, readonly=readonly,
                  leased_since=None if idle else health_metrics.monotonic())
    by_id[id(conn)] = record
    by_path.setdefault(record["path"], {})[id(conn)] = record
    # 线程退出不是物理关闭证明，未确认的连接及容量保留。
    with _HELD_LOCK:
        _HELD_CONNECTIONS[(record["pid"], id(conn))] = record
        _HELD_PATH_COUNTS[record["path"]] += 1
        _note_held_locked(record)
    return conn


# LLM: 只看本线程登记、正借出（非 idle）的物理连接；已关闭的连接读 in_transaction 会抛 ProgrammingError，跳过。
# 函数用途: 判断当前线程是否借出着处在事务中的运行库/作用域连接（S3-4：事务内不进入容量等待）。
def thread_holds_runtime_transaction() -> bool:
    by_id, _ = _records()
    for record in tuple(by_id.values()):
        if record["idle"]:
            continue
        try:
            if sqlite3.Connection.in_transaction.__get__(record["conn"]):
                return True
        except sqlite3.ProgrammingError:
            continue
    return False


def offer_runtime_connection_cache(conn) -> bool:
    record = _records()[0].get(id(conn))
    return bool(record is not None and record.get("capacity") is not None and record["capacity"].offer_cache())


def mark_runtime_connection_idle(conn, idle, detach=None):
    record = _records()[0].get(id(conn))
    if record is not None:
        if record["idle"] != idle:
            # S2-8：借出起点供健康快照报最老租期（WAL 回绕被长读者挡住时的诊断）。
            record["leased_since"] = None if idle else health_metrics.monotonic()
        record["idle"] = idle
        with _HELD_LOCK:
            _note_held_locked(record)
        if detach is not None:
            record["detach"] = detach


def _release_confirmed_runtime_connection(record) -> None:
    with _HELD_LOCK:
        if _HELD_CONNECTIONS.pop((record["pid"], id(record["conn"])), None) is not None:
            path = record["path"]
            _HELD_PATH_COUNTS[path] -= 1
            if not _HELD_PATH_COUNTS[path]:
                del _HELD_PATH_COUNTS[path]
                _QUIET_FOLDERS.pop(path, None)
                _SERVED_AT.pop(path, None)
        _HELD_FEED.set(id(record["conn"]), None)
    try:
        record["guard"].__exit__(None, None, None)
    finally:
        capacity = record.get("capacity")
        if capacity is not None:
            capacity.release()
    # B5B：借出归还、停放逐出、过期清理与借出核对，均在确认关闭后复核代次；不持登记锁。
    _prune_parked_epoch(record["path"])


def release_closed_runtime_connection(conn):
    """只由创建线程确认 C 层连接已关闭；close 抛错前未关闭时保留 SH 和强引用。"""
    by_id, by_path = _records()
    record = by_id.get(id(conn))
    if record is None:
        return True
    if record["pid"] != os.getpid() or record["thread"] is not threading.current_thread():
        return False
    try:
        sqlite3.Connection.in_transaction.__get__(conn)
    except sqlite3.ProgrammingError:
        by_id.pop(id(conn))
        group = by_path[record["path"]]
        group.pop(id(conn))
        if not group:
            by_path.pop(record["path"])
        _release_confirmed_runtime_connection(record)
        return True
    return False


# LLM: T8-01：SQLite 在一个库的最后一条连接关闭时做 checkpoint，把 WAL 写回主文件再删掉 WAL。库已判结构损坏时，这会把
#   WAL 页写进损坏的主文件：毁掉恢复要原样备份的四文件证据，还可能拼出库头完好、其余页是坏的半新半旧库，骗过下次
#   打开的库头探针。关闭这类连接前关掉关闭时 checkpoint，WAL 原样留给恢复备份；候选发布时旧 WAL 随旧库一起清掉。
#   Python 3.11 没有 setconfig，照旧关闭。不抛异常。
# 函数用途: 让这条连接关闭时不做 checkpoint。
def suppress_close_checkpoint(conn) -> None:
    flag = getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None)
    setconfig = getattr(sqlite3.Connection, "setconfig", None)
    if flag is None or setconfig is None:
        return
    try:
        setconfig(conn, flag, True)
    except sqlite3.Error:
        pass


# 函数用途: 判断该库是否有待处理的结构损坏恢复意图（关闭连接时据此不做 checkpoint）。
def _corruption_recovery_pending(path) -> bool:
    return runtime_db_recovery_pending(path) and runtime_db_corruption_recovery_pending(path)


# LLM: Q-09：连接被标损坏（退役停放连接时本进程同库连接一并标记）或该库有待处理的结构损坏意图时，关闭不做 checkpoint。
# 函数用途: 物理关闭一条受守护连接并确认关闭后归还登记。
def close_runtime_connection(conn):
    record = _records()[0].get(id(conn))
    if record is not None and (record.get("damaged") or _corruption_recovery_pending(record["path"])):
        suppress_close_checkpoint(conn)
    try:
        conn.close()
    except BaseException:
        release_closed_runtime_connection(conn)
        raise
    if not release_closed_runtime_connection(conn):
        raise RuntimeDatabaseDeferred("physical_close_unconfirmed")


def record_runtime_corruption(conn):
    record = _records()[0].get(id(conn))
    if (record is not None and not record["readonly"]
            and record["pid"] == os.getpid() and record["thread"] is threading.current_thread()):
        request_runtime_db_recovery(record["path"], reason="sqlite_structural_error")


# LLM: 恢复入口调用；本线程只关闲置项，停放栈（S3-11a）不属于任何线程、整库关闭。返回值不是跨进程排空证明。
# 函数用途: 退役该库本线程闲置连接与全部停放连接。
def retire_idle_runtime_connections(path):
    """只遍历本线程、该库的活连接；True 只表示本地排空，跨进程证明仍须 EX。

    S3-11a：同时关闭该库在跨线程停放栈里的全部连接（任何线程都能关），并使该库停放代次加一。
    """
    retire_parked_runtime_connections(_path(path))
    return _retire_thread_idle(path)


def retire_local_idle_runtime_connections(path):
    """读门在进入投影层前也可能看到恢复意图，收齐同库的空闲读模式，保留其它线程的写租期。"""
    path = _path(path)
    with _PARKED_LOCK:
        readers = [_parked_pop_locked(key) for key in tuple(_PARKED_BY_PATH.get(path, ()))
                   if _PARKED[key][-1]["readonly"]]
    for record in readers:
        _close_parked_quietly(record)
    return _retire_thread_idle(path)


def _retire_thread_idle(path):
    group = _records()[1].get(_path(path), {})
    for record in tuple(group.values()):
        if record["pid"] != os.getpid() or record["thread"] is not threading.current_thread() or not record["idle"]:
            continue
        if record["detach"] is not None:
            record["detach"]()
        try:
            close_runtime_connection(record["conn"])
        except Exception:
            pass  # 未确认关闭的记录继续持门，下一次原恢复入口可重试。
    return not group


# LLM: S3-11a：库文件与代次锁侧车的 (dev, ino) 是换库的唯一依据（I6）；size/mtime/ctime 不参与。任一缺失或不可读
#   都返回 None，调用方必须当作"不再是同一库"。只做两次 lstat，不打开任何 SQLite 文件。
# 函数用途: 读出库文件与 .generation.lock 的身份，供停放连接绑定与借出核对。
def _parked_facts(path):
    lock = path.with_name(path.name + ".generation.lock")
    try:
        db, guard = os.lstat(path), os.lstat(lock)
    except OSError:
        return None
    return (db.st_dev, db.st_ino), (guard.st_dev, guard.st_ino)


def file_identity_this_wakeup(path):
    """库文件是哪一个（设备号、inode）；这次唤醒里已经看过就不再看。没有这个文件返回 None。"""
    info = _lstat_or_none(path) if _CONNECTIONS.wakeup is None else database_file(path)
    return None if info is None else (info.st_dev, info.st_ino)


# LLM: T4-10：可停放打开在原生打开之前（代次门已持 SH）取一次身份，交给 mark_runtime_connection_shareable 比对；
#   与 _parked_facts 同一判定，只做两次 lstat。
# 函数用途: 返回库文件与代次锁的当前身份；任一缺失或不可读为 None。
def parked_runtime_facts(path):
    return _parked_facts(_path(path))


def _parked_epoch_locked(path):
    # 删除表项代表旧租约失效。随后同路径再开也只能取到更大的显式代次。
    epoch = _PARKED_EPOCHS.get(path)
    if epoch is None:
        epoch = _PARKED_EPOCHS[path] = next(_PARKED_EPOCH_SEQUENCE)
    return epoch


# LLM: S3-11a：只给按 shareable 打开（check_same_thread=False、可跟踪游标）的写模式受守护连接用，由打开它的线程在
#   登记之后立即调用；只读预约（readonly_sqlite）与没有额度票据的连接不停放。绑定的是打开那一刻的身份、代次与连接属性，
#   文件头已在这次打开里核过（S3-2），之后借出不再探针。
#   T4-10：opened_facts 是原生打开之前取的身份；此刻的身份与它不同（打开前后之间库被原位替换），连接拿着的可能是旧
#   inode，不能盖上新身份去停放，照旧线程私有、归还即关闭。合作的换库者要持 EX，开库前已持的 SH 挡住它们；这里防的
#   是绕过代次门的替换。
# 函数用途: 把刚打开的受守护连接标为可停放，返回是否标记成功。
def mark_runtime_connection_shareable(conn, key, opened_facts=None, *, idle_from: float | None = None) -> bool:
    """idle_from 给后台车道用：它新开的连接停放后，从最近一次答这个人的时刻算闲置，不替他续期。"""
    record = _records()[0].get(id(conn))
    if record is None or record["readonly"] or record.get("capacity") is None:
        return False
    # 本线程持该库 EX 时打开的连接，代次门借的是 EX 描述符的副本（见 runtime_db_generation_guard）；停放它会把 EX
    #   延长到 EX 作用域之外，本进程与别的进程此后的 SH 打开全都报 generation_busy。这种连接照旧归还即关闭。
    if runtime_db_exclusive_owned(record["path"]):
        return False
    facts = _parked_facts(record["path"])
    if facts is None or facts != opened_facts:
        return False
    with _PARKED_LOCK:
        epoch = _parked_epoch_locked(record["path"])
    record.update(shared=key, facts=facts, epoch=epoch,
                  attributes=(conn.row_factory, conn.text_factory, conn.isolation_level))
    if idle_from is None:
        _SERVED_AT[record["path"]] = time.monotonic()
    else:
        record["idle_from"] = idle_from
    return True


# 函数用途: 最近一次因为答这个人而用到这个库的时刻；本进程已经没有它的连接，或者闲置期限已过，就是 None。
def runtime_connection_served_at(path) -> float | None:
    from ..io.sqlite_pool import SQLITE_POOL_IDLE_TIMEOUT_SECONDS

    served_at = _SERVED_AT.get(_path(path))
    if served_at is None or time.monotonic() - served_at >= SQLITE_POOL_IDLE_TIMEOUT_SECONDS:
        return None
    return served_at


def connect_projection_reader(connect, key):
    """SH 到连接登记之间也可能有人取 EX。先记住开库前的代次，期间退役则归还即关。"""
    path = key[0]
    with _PARKED_LOCK:
        _OPENING_READERS[path] += 1
        epoch = _parked_epoch_locked(path)
    try:
        conn = connect()
    finally:
        with _PARKED_LOCK:
            _OPENING_READERS[path] -= 1
            if not _OPENING_READERS[path]:
                del _OPENING_READERS[path]
        _prune_parked_epoch(path)
    record = _records()[0][id(conn)]
    if record["readonly"] and not runtime_db_exclusive_owned(path):
        record.update(shared=key, epoch=epoch, attributes=(conn.row_factory, conn.text_factory, conn.isolation_level))
    return conn


def retain_projection_reader(key):
    with _PARKED_LOCK:
        _READER_USERS[key] += 1


def discard_projection_reader(key):
    """最后一个作用域关闭时摘下空闲连接。已被 EX 收走的连接没有第二个关闭者。"""
    with _PARKED_LOCK:
        _READER_USERS[key] -= 1
        if _READER_USERS[key]:
            return
        del _READER_USERS[key]
        record = _parked_pop_locked(key)
    if record is not None:
        _close_parked(record)


# LLM: S3-7 的归还清单：有语句错误的不复用；先清空授权、进度与跟踪回调（否则借用者装的授权会拒绝 ROLLBACK、进度回调
#   会中断它）；再回滚未结束事务、关闭本次游标；行/文本工厂与 isolation_level 恢复为打开时的值。任何 sqlite3.Error 都返回假，
#   由调用方物理关闭；其它异常照常上抛。
# 函数用途: 把用完的连接复位成可以交给任意线程的状态；成功返回真。
def _scrub_for_parking(conn, record) -> bool:
    if getattr(conn, "_lease_error", None) is not None:
        return False
    try:
        conn.set_authorizer(None)
        conn.set_progress_handler(None, 0)
        conn.set_trace_callback(None)
        if conn.in_transaction:
            conn.rollback()
        close_cursors = getattr(conn, "close_lease_cursors", None)
        if close_cursors is not None:
            close_cursors()
        row_factory, text_factory, isolation_level = record["attributes"]
        conn.row_factory, conn.text_factory = row_factory, text_factory
        if conn.isolation_level != isolation_level:
            conn.isolation_level = isolation_level
        return not conn.in_transaction
    except sqlite3.Error:
        return False


# LLM: 停放前的核对：无恢复意图、库与代次锁身份未变、额度票据拿到缓存名额（只有 ordinary 车道能拿到，控制面连接从不停放）。
# 函数用途: 判断一条已复位的连接此刻能否停放。
def _parkable(record) -> bool:
    # 投影读有自己的读前、读后核验。刚验过的主库不在归还时重复取样。
    if not record["readonly"] and (runtime_db_recovery_pending(record["path"])
                                   or database_facts(record["path"]) != record["facts"]):
        return False
    return bool(record["capacity"].offer_cache())


# LLM: S3-11a：只由当前借用线程在借用结束后调用（借出的租期须已失效）；成功后调用方不得再碰该连接。复位或核对任何一步
#   失败都物理关闭：关闭确认之后才退出 SH 门、归还额度（I11）。不可停放的连接（非 shareable、他线程或他进程的登记）
#   同样直接关闭，所以调用方可以把它当作 close_runtime_connection 的替代。T5A-23：退役时仍借出中的连接（代次已不符）
#   归还即关闭，关完若该库已无活连接就删掉代次表项，不再留到下一次退役该库（动态库路径会一直留着）。
# 函数用途: 把用完的可停放连接复位、核对后放回跨线程停放栈；不能停放就物理关闭。返回是否已停放。
def park_runtime_connection(conn) -> bool:
    capacity = parked_process_capacity()
    by_id, by_path = _records()
    record = by_id.get(id(conn))
    if (record is None or record.get("shared") is None or record["pid"] != os.getpid()
            or record["thread"] is not threading.current_thread()):
        close_runtime_connection(conn)
        return False
    try:
        clean = _scrub_for_parking(conn, record) and _parkable(record)
    except BaseException as error:
        try:
            close_runtime_connection(conn)
        except BaseException as cleanup:
            error.sqlite_cleanup_error = cleanup
        raise
    if not clean:
        close_runtime_connection(conn)
        return False
    path = record["path"]
    by_id.pop(id(conn))
    group = by_path[path]
    group.pop(id(conn))
    if not group:
        by_path.pop(path)
    record.update(thread=None, idle=True, detach=None, leased_since=None)
    with _HELD_LOCK:
        _note_held_locked(record)
    with _PARKED_LOCK:
        same_db = _PARKED_PATH_COUNTS.get(path, 0)
        total = len(_PARKED_LRU)
        retired = _PARKED_EPOCHS.get(path) != record["epoch"]
        duplicate = record["readonly"] and record["shared"] in _PARKED
        parked = not retired and not duplicate and same_db < SQLITE_PARKED_PER_DB_COUNT and total < capacity
        if parked:
            idle_from = record.pop("idle_from", None)
            if idle_from is None:
                idle_from = _SERVED_AT[path] = time.monotonic()
            record["parked_since"] = idle_from
            _parked_push_locked(record["shared"], record)
    if not parked:
        _close_parked(record)
        if retired:
            _prune_parked_epoch(path)
        return False
    # T4-03：停放不归还额度票据（连接仍占着库、进程与 FD 额度），与池把连接放回空闲栈同型（S3 复审 D-P1-2）：
    #   通知容量账本，排队的准入者醒来先回收这条停放连接再重试，不必睡满准入期限。在停放锁外调用。
    from ..io.sqlite_pool import note_sqlite_capacity_progress

    note_sqlite_capacity_progress(path)
    return True


# LLM: S3-11b：停放即计入连接账本的缓存（sqlite_cached），所以全进程停放总数的上限就取账本当前生效的进程缓存上限
#   （常数与 S3-6 容量画像取大），不再另设更紧的固定值；停放是作用域缓存的跨线程版本，两者共用这份额度，FD 受压时
#   账本最先回收停放连接。每库上限 SQLITE_PARKED_PER_DB_COUNT 不变。在停放锁外调用。
# 函数用途: 返回本进程停放连接总数的上限。
def parked_process_capacity() -> int:
    from ..io.sqlite_pool import sqlite_capacity_limits

    return int(sqlite_capacity_limits()["cache_per_process"])


def _borrow_index_locked(key: tuple) -> int:
    # 短读比写者晚归还时，直接取栈顶会重新读一遍写者已有的页。同库同类至多三条，
    # 只比较 SQLite 自带的内存计数，不发 SQL、不调换清退顺序。相同时仍取最后归还的。
    stack = _PARKED.get(key)
    if not stack or len(stack) == 1 or stack[-1]["readonly"]:
        return -1
    pid = os.getpid()
    selected, most = -1, -1
    for index in reversed(range(len(stack))):
        record = stack[index]
        if record["pid"] != pid:
            return -1
        changed = record["conn"].total_changes
        if changed > most:
            selected, most = index, changed
    return selected


# LLM: S3-11a：取一条停放记录，在停放锁外核对：同进程、停放代次未变、未超空闲期限、无恢复意图、库与代次锁身份
#   未变。身份不符即视为换库：关闭它并退役该库全部停放连接（I6），返回 None 让调用方走原新开路径（重新探库头）。
#   成功后记录转入本线程登记，之后由本线程照常归还、停放或关闭；"事务内不等待"与损坏登记都看本线程登记，不受影响。
# 函数用途: 从跨线程停放栈借出一条可用的受守护连接；没有可用的返回 None。
def checkout_parked_runtime_connection(key, *, renew=True):
    """renew 为假时只是借用一下，归还后仍按原来的停放时刻算闲置。"""
    from ..io.sqlite_pool import SQLITE_POOL_IDLE_TIMEOUT_SECONDS

    while True:
        with _PARKED_LOCK:
            record = _parked_pop_locked(key, _borrow_index_locked(key))
            if record is None:
                return None
            epoch = _PARKED_EPOCHS.get(record["path"])
        path = record["path"]
        if record["pid"] != os.getpid():
            _INHERITED_PARKED.append({key: [record]})
            continue
        if (record["epoch"] != epoch or time.monotonic() - record["parked_since"] >= SQLITE_POOL_IDLE_TIMEOUT_SECONDS
                or (not record["readonly"] and runtime_db_recovery_pending(path))):
            _close_parked_quietly(record)
            continue
        if not record["readonly"] and database_facts(path) != record["facts"]:
            _close_parked_quietly(record)
            retire_parked_runtime_connections(path)
            return None
        record.update(thread=threading.current_thread(), idle=False, leased_since=health_metrics.monotonic())
        with _HELD_LOCK:
            _note_held_locked(record)
        parked_since = record.pop("parked_since")
        if renew:
            _SERVED_AT[path] = time.monotonic()
        else:
            record["idle_from"] = parked_since
        by_id, by_path = _records()
        conn = record["conn"]
        by_id[id(conn)] = record
        by_path.setdefault(path, {})[id(conn)] = record
        return conn


# LLM: 只用于已从停放栈摘下、不属于任何线程的记录；连接以 check_same_thread=False 打开，任一线程都能关。关闭确认之后才
#   摘除 _HELD_CONNECTIONS、退出 SH 门、归还额度（I11）；未确认关闭则保留强引用，门与额度照旧占着，等下次退役重试。
#   T4-02：未确认表的追加与退役里的扫描、摘除同在 _PARKED_LOCK 下（调用方都在停放锁外调用本函数）。
#   T8-01：记录被判库已损坏（damaged）或该库有待处理的结构损坏意图时，关闭不做 checkpoint（见 suppress_close_checkpoint）。
# 函数用途: 物理关闭一条停放记录；返回是否确认关闭。
def _close_parked(record) -> bool:
    conn = record["conn"]
    if record.get("damaged") or _corruption_recovery_pending(record["path"]):
        suppress_close_checkpoint(conn)
    try:
        sqlite3.Connection.close(conn)
    except BaseException:
        with _PARKED_LOCK:
            _UNCLOSED_PARKED.append(record)
        raise
    try:
        sqlite3.Connection.in_transaction.__get__(conn)
    except sqlite3.ProgrammingError:
        pass
    else:
        with _PARKED_LOCK:
            _UNCLOSED_PARKED.append(record)
        return False
    _release_confirmed_runtime_connection(record)
    return True


# 函数用途: 关闭一条停放记录，普通异常只留待下次退役重试（与 retire_idle_runtime_connections 的忽略语义一致）。
def _close_parked_quietly(record) -> bool:
    try:
        return _close_parked(record)
    except Exception:
        return False


# LLM: S3-11a：恢复、换库与意图处理的入口。先给该库换一个新的停放代次（借出中的连接归还时就不再停放），再在锁外逐条
#   物理关闭；之前关闭未确认的记录一并重试。返回确认关闭的条数。T4-02：关完之后该库已无活连接时删掉代次表项。
#   T8-01：damaged 为真（借出时发现库头已坏）时这些连接关闭都不做 checkpoint，不把 WAL 写进损坏的主文件。
#   Q-09：恢复意图写下之前，本进程其它线程还借出着的同库连接也会归还或关闭；一并标损坏，它们关闭时同样不 checkpoint。
# 函数用途: 退役该库在跨线程停放栈里的全部连接。
def retire_parked_runtime_connections(path, *, damaged: bool = False) -> int:
    with _PARKED_LOCK:
        _PARKED_EPOCHS[path] = next(_PARKED_EPOCH_SEQUENCE)
        records = _parked_pop_path_locked(path)
        retry = [record for record in _UNCLOSED_PARKED if record["path"] == path and record["pid"] == os.getpid()]
        for record in retry:
            _UNCLOSED_PARKED.remove(record)
    if damaged:
        pid = os.getpid()
        with _HELD_LOCK:
            for record in _HELD_CONNECTIONS.values():
                if record["path"] == path and record["pid"] == pid:
                    record["damaged"] = True
        for record in (*records, *retry):
            record["damaged"] = True
    closed = sum(_close_parked_quietly(record) for record in (*records, *retry))
    _prune_parked_epoch(path)
    return closed


# LLM: T4-02：该库在本进程已无活连接登记（借出中、停放中、关闭未确认的都留在 _HELD_CONNECTIONS 里）时删掉代次表项。
#   先在 _HELD_LOCK 下看登记、再在 _PARKED_LOCK 下删，两把锁不嵌套。两步之间新开并标记的连接拿到的是删前的值，
#   删后与空表项不等，只会归还即关闭（保守）；之后再退役取到的是全局更大的新值，不会与任何旧连接的代次相等。
#   退役时仍有借出中的连接，表项就留到下一次退役该库（恢复流程本就会在 EX 前再退役一次）。
#   B5B：每次确认关闭（受守护连接与停放记录）都调用本函数；该库不在代次表里（未停放或已删）时直接返回、不取锁，
#   常态只是一次字典成员查找。不取锁读成员与并发退役交错时，那次退役收尾自己还会再调一次，表项不会漏删。
# 函数用途: 删除已无活连接的库的停放代次表项。
def _prune_parked_epoch(path) -> None:
    if path not in _PARKED_EPOCHS:
        return
    with _HELD_LOCK:
        if path in _HELD_PATH_COUNTS:
            return
    with _PARKED_LOCK:
        if path not in _PARKED_PATH_COUNTS and path not in _OPENING_READERS:
            _PARKED_EPOCHS.pop(path, None)


# LLM: T4-16：只读停放栈是否非空（不取锁读一次字典真值，两种构建上都安全，读到旧值只影响一次等待上限）；
#   控制回执退役车道据此给空载等待加上限，外部恢复意图不必等满空载封顶。
# 函数用途: 返回本进程此刻是否有跨线程停放的连接。
def parked_runtime_connections_present() -> bool:
    return bool(_PARKED or _UNCLOSED_PARKED)


# LLM: S3-11a：容量或 FD 受压时最先回收的对象（不属于任何线程）。path 为 None 时取全进程最早停放的一条，否则只取该库的。
# 函数用途: 回收一条停放连接；返回是否回收了。
def evict_parked_runtime_connection(path=None, *, before=None) -> bool:
    with _PARKED_LOCK:
        if path is None:
            record = next(iter(_PARKED_LRU.values()), None)
        else:
            keys = _PARKED_BY_PATH.get(path)
            record = (
                min(
                    (_PARKED[key][0] for key in keys),
                    key=lambda item: item["parked_since"],
                )
                if keys
                else None
            )
        if record is None or (before is not None and record["parked_since"] >= before):
            return False
        _parked_pop_locked(record["shared"], 0)
    _close_parked_quietly(record)
    return True


# LLM: S3-11a：由 retire_idle_connections（Gateway 退役段定期调用）驱动：已有恢复意图的库全部退役（外部进程的 EX
#   不必等到空闲期限），停放超过 SQLITE_POOL_IDLE_TIMEOUT_SECONDS 的逐条关闭。每个停放库只多一次意图 lexists。
# 函数用途: 清理到期或待恢复库的停放连接；返回确认关闭的条数。
def unclosed_parked_retirement_candidates(deadline):
    """从未确认关闭表领取重试，物理关闭仍由现有收尾函数确认。"""
    global _UNCLOSED_RETIREMENT_CURSOR
    if not _PARKED_LOCK.acquire(blocking=False):
        return
    try:
        remaining = len(_UNCLOSED_PARKED)
    finally:
        _PARKED_LOCK.release()
    for _ in range(remaining):
        if time.monotonic() >= deadline or not _PARKED_LOCK.acquire(blocking=False):
            return
        try:
            if not _UNCLOSED_PARKED:
                return
            index = _UNCLOSED_RETIREMENT_CURSOR % len(_UNCLOSED_PARKED)
            _UNCLOSED_RETIREMENT_CURSOR = index + 1
            retry = _UNCLOSED_PARKED[index]
            tail = _UNCLOSED_PARKED.pop()
            if index < len(_UNCLOSED_PARKED):
                _UNCLOSED_PARKED[index] = tail
        finally:
            _PARKED_LOCK.release()
        yield int(_close_parked_quietly(retry))


# measured: 2026-12-24 逐条账单：清退车道约 2.2 秒一轮，两个人说话时每轮给每个停放的库看一眼旁边有没有恢复意图，一句话 11～22 次；
#   停放前刚看过，本进程发表意图会换令牌，只剩别的进程要独占这个库时要靠这一眼：它最多多等 10 秒（空闲期限是 60 秒）。
_PARKED_INTENT_LOOK_SECONDS = 10.0


# 函数用途: 这条停放连接的库旁边该不该再看一眼有没有恢复意图；要看就记下这次看的时刻。
def _parked_intent_look_due(record, now) -> bool:
    revision, looked_at = record.get("intent_look", (None, 0.0))
    if revision is _INTENT_REVISION and now - max(looked_at, record["parked_since"]) < _PARKED_INTENT_LOOK_SECONDS:
        return False
    record["intent_look"] = _INTENT_REVISION, now
    return True


def parked_retirement_candidates(now, deadline):
    """轮转停放栈，每次最多领取一条，探测恢复意图时不持停放锁。"""
    from ..io.sqlite_pool import SQLITE_POOL_IDLE_TIMEOUT_SECONDS

    if not _PARKED_LOCK.acquire(blocking=False):
        return
    try:
        remaining = len(_PARKED)
    finally:
        _PARKED_LOCK.release()
    asked: dict[str, bool] = {}  # 同一个库停着几条连接，这一片里只问一次
    for _ in range(remaining):
        if time.monotonic() >= deadline or not _PARKED_LOCK.acquire(blocking=False):
            return
        try:
            if not _PARKED:
                return
            key = next(iter(_PARKED))
            record = _PARKED[key][0]
            parked_since = record["parked_since"]
            _PARKED.move_to_end(key)
        finally:
            _PARKED_LOCK.release()
        if (pending := asked.get(key[0])) is None:
            pending = _parked_intent_look_due(record, now) and runtime_db_recovery_pending(key[0])
            asked[key[0]] = pending
        claimed = False
        if ((pending or now - parked_since >= SQLITE_POOL_IDLE_TIMEOUT_SECONDS)
                and time.monotonic() < deadline and _PARKED_LOCK.acquire(blocking=False)):
            try:
                stack = _PARKED.get(key)
                if stack and stack[0] is record and record.get("parked_since") == parked_since:
                    if pending and _PARKED_EPOCHS.get(key[0]) == record["epoch"]:
                        _PARKED_EPOCHS[key[0]] = next(_PARKED_EPOCH_SEQUENCE)
                    _parked_pop_locked(key, 0)
                    claimed = True
            finally:
                _PARKED_LOCK.release()
        yield int(claimed and _close_parked_quietly(record))


def sweep_parked_runtime_connections(now, *, path: Path | None = None) -> int:
    from ..io.sqlite_pool import SQLITE_POOL_IDLE_TIMEOUT_SECONDS

    target = None if path is None else _path(path)
    with _PARKED_LOCK:
        if target is None:
            paths = tuple(_PARKED_BY_PATH)
        else:
            paths = (target,) if target in _PARKED_BY_PATH else ()
    closed = sum(retire_parked_runtime_connections(item) for item in paths if runtime_db_recovery_pending(item))
    expired = []
    with _PARKED_LOCK:
        items = (
            tuple((key, _PARKED[key]) for key in tuple(_PARKED_BY_PATH.get(target, ())))
            if target is not None
            else tuple(_PARKED.items())
        )
        for key, stack in items:
            keep = [record for record in stack if now - record["parked_since"] < SQLITE_POOL_IDLE_TIMEOUT_SECONDS]
            removed = [record for record in stack if now - record["parked_since"] >= SQLITE_POOL_IDLE_TIMEOUT_SECONDS]
            if not removed:
                continue
            expired.extend(removed)
            db_path = key[0]
            if keep:
                _PARKED[key] = keep
            else:
                del _PARKED[key]
                keys_for_path = _PARKED_BY_PATH[db_path]
                del keys_for_path[key]
                if not keys_for_path:
                    del _PARKED_BY_PATH[db_path]
            remaining = _PARKED_PATH_COUNTS[db_path] - len(removed)
            if remaining > 0:
                _PARKED_PATH_COUNTS[db_path] = remaining
            else:
                del _PARKED_PATH_COUNTS[db_path]
        for record in expired:
            del _PARKED_LRU[id(record)]
    return closed + sum(_close_parked_quietly(record) for record in expired)
