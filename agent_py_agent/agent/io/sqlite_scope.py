# LLM: SQLite缓存与非缓存连接都由创建者作用域回收；退出后复制Context不得复活缓存；异地归还只失效租期，不解析owner或授权。
# 模块用途: 提供请求级连接上下文，作用域外保持原短连接行为。

from __future__ import annotations

import enum
import os
import sqlite3
import stat
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from ..common import step_looks
from ..common.cache_freshness import cache_entry_trustworthy
from ..runtime_db.recovery_guard import (
    RUNTIME_PARKED_TAG,
    RuntimeDatabaseDeferred,
    checkout_parked_runtime_connection,
    close_runtime_connection,
    connect_projection_reader,
    current_sqlite_wakeup,
    database_file,
    discard_projection_reader,
    file_identity_this_wakeup,
    guarded_runtime_connect,
    mark_runtime_connection_idle,
    mark_runtime_connection_shareable,
    offer_runtime_connection_cache,
    park_runtime_connection,
    parked_runtime_facts,
    request_runtime_db_recovery,
    retain_projection_reader,
    retire_idle_runtime_connections,
    retire_parked_runtime_connections,
    runtime_connection_served_at,
    runtime_db_corruption_recovery_pending,
    runtime_db_exclusive_owned,
    runtime_db_recovery_pending,
    sqlite_wakeup,
    suppress_close_checkpoint,
)
from . import sqlite_pool
from .sqlite_connection import TrackedSQLiteConnection, sqlite_error_details
from .sqlite_lease import SQLiteConnectionLease


# LLM: 落盘等级按事务的恢复职责选择而非配置：效果前事实必须随提交同步；效果后观察可由下一次同步或检查点带走，丢失时恢复仍保守。
# 类用途: 声明一次写事务提交时 SQLite 的 synchronous 等级（值即 PRAGMA 取值）。
class SQLiteCommitDurability(enum.Enum):
    # “可能已执行”的事实（工具 claim→EXECUTING）：断电不得丢，UNKNOWN 恢复依赖它。
    PRE_EFFECT = "FULL"
    # 结算/事件/观察行：断电丢失时行停在 EXECUTING，由恢复按 UNKNOWN 保守收口。
    POST_EFFECT = "NORMAL"


# 当前上下文声明的写事务落盘等级；None 表示未声明，写栅栏沿连接自身默认等级。
_SQLITE_COMMIT_DURABILITY: ContextVar[SQLiteCommitDurability | None] = ContextVar(
    "sqlite_commit_durability", default=None)


# LLM: 只设置本上下文后续开始的写事务等级，不打开连接、不提交；退出无条件恢复外层声明，未声明者沿连接默认等级。
# 函数用途: 为一段代码中的运行库写事务声明落盘等级。
@contextmanager
def sqlite_commit_durability(durability: SQLiteCommitDurability) -> Iterator[None]:
    if not isinstance(durability, SQLiteCommitDurability):
        raise TypeError("sqlite commit durability must be a SQLiteCommitDurability member")
    token = _SQLITE_COMMIT_DURABILITY.set(durability)
    try:
        yield
    finally:
        _SQLITE_COMMIT_DURABILITY.reset(token)


# LLM: 只读当前上下文声明，None 表示调用方未声明、写栅栏须恢复连接自身默认等级。
# 函数用途: 返回当前写事务应使用的落盘等级。
def current_commit_durability() -> SQLiteCommitDurability | None:
    return _SQLITE_COMMIT_DURABILITY.get()


def ensure_private_sqlite_birth(path: Path, *, parent_fd: int | None = None) -> bool:
    """未发表出生FD先关闭再发表，发表的名字从一开始就只有一个链接；已存在主库只核身份。

    parent_fd 非空时它是唯一父目录权威，path 只贡献叶子名，不重开或跟随 path.parent。
    两者前后位置一致性由调用者原 verify 边界核验；本函数不签发路径或 owner 权限。
    """
    import secrets
    import tempfile

    from ..common import nofollow_fs as fs

    path = Path(path)
    if path.name in {"", ".", ".."}:
        raise ValueError("SQLITE_BIRTH_INVALID_LEAF: path must name a database leaf; not_started")
    if parent_fd is not None and (type(parent_fd) is not int or parent_fd < 0):
        raise ValueError("SQLITE_BIRTH_INVALID_PARENT_FD: parent_fd must be a nonnegative integer; not_started")
    target = path if parent_fd is None else path.name
    parent_args = {} if parent_fd is None else {"dir_fd": parent_fd}
    try:
        existing = os.stat(target, follow_symlinks=False, **parent_args)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(existing.st_mode):
            raise ValueError("SQLITE_BIRTH_INVALID_EXISTING_FILE: require regular database; not_started")
        return False
    if parent_fd is None:
        descriptor, birth = tempfile.mkstemp(prefix=f".{path.name}.birth-", dir=path.parent)
    else:
        birth = f".{path.name}.birth-{secrets.token_hex(16)}"
        descriptor = os.open(birth, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                             0o600, dir_fd=parent_fd)
    published = False
    try:
        # 此时规范路径尚未引用这个inode，任何已打开的SQLite连接都不可能持它的锁。
        os.close(descriptor)
        try:
            fs.publish_exclusive(birth, target, directory=parent_fd)
            published = True
        except FileExistsError:
            if not stat.S_ISREG(os.stat(target, follow_symlinks=False, **parent_args).st_mode):
                raise ValueError("SQLITE_BIRTH_INVALID_RACING_FILE: require regular database; not_started") from None
            return False
        except PermissionError as exc:
            raise PermissionError(
                "SQLITE_BIRTH_PUBLICATION_DENIED: database not_started; allow same-directory rename "
                "publication before retry; direct O_EXCL creation is unsafe with concurrent SQLite connections"
            ) from exc
        return True
    finally:
        if not published:
            try:
                os.unlink(birth, **parent_args)
            # absent: 目录刚被整个移走时临时名也不在了，让原来的错误上抛
            except FileNotFoundError:
                pass


def ensure_private_projection_birth(path: Path, *, parent_fd: int | None) -> None:
    """写端先发表现有代次门的空文件，再发表投影。只读端不建文件，旧库没有门时仍短读。"""
    if os.name == "posix":
        ensure_private_sqlite_birth(path.with_name(path.name + ".generation.lock"), parent_fd=parent_fd)
    ensure_private_sqlite_birth(path, parent_fd=parent_fd)


# LLM: 已有主库只看元数据。为了核对而另开再关它的描述符，会释放本进程其它连接在它上面的全部记录锁。
#   受信根自身是链接时跟随一次，其下每一级和库文件本身都不跟随链接，库须为普通单链接文件；缺失目录按 0700、库按 0600 新建。
# 函数用途: 保证受管目录里这个库的主文件存在，返回它的元数据。
def ensure_private_sqlite_beneath(root: str | Path, relative_parts: tuple[str, ...]) -> os.stat_result:
    from ..common import nofollow_fs as fs

    root = fs.resolve_existing_symlink_anchor(root)
    if not fs._supports_dir_fd():
        target = fs._portable_path(root, relative_parts, create=True)
        ensure_private_sqlite_birth(target)
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise fs.NoFollowPathError("managed database is not a regular single-link file")
        return info
    try:
        return fs.stat_regular_file_beneath(root, relative_parts)
    except FileNotFoundError:
        parent = fs.open_directory_beneath(root, relative_parts[:-1], create=True)
        try:
            ensure_private_sqlite_birth(Path(relative_parts[-1]), parent_fd=parent)
        finally:
            os.close(parent)
        return fs.stat_regular_file_beneath(root, relative_parts)


# 一个 WAL 库约三个句柄；每作用域八条仅限制闲置缓存，不是进程上限，也不限制在用的嵌套短连接。
_SQLITE_SCOPE_MAX_CONNECTIONS_COUNT = 8


class _GuardedKey(NamedTuple):
    pid: int
    thread_id: int
    path: Path
    read_only: bool
    shared: object | None
    timeout: float | None


class _BudgetedKey(NamedTuple):
    pid: int
    thread_id: int
    path: Path
    kind: tuple


_ScopeKey = _GuardedKey | _BudgetedKey | tuple[int, int, Path, tuple]


# LLM: 每项只持有一条物理连接及打开时文件身份；在用时绝不能再次借出，避免内层提交外层事务。
# 类用途: 记录缓存连接是否空闲，以及它实际对应的库文件。
@dataclass
class _ConnectionEntry:
    conn: sqlite3.Connection
    file_identity: tuple
    in_use: bool = True
    cacheable: bool = False


@dataclass
class _ReadSlot:
    parked: tuple
    active: bool = False


# LLM: 复制Context不转移PID/Thread所有权或延长寿命；closed由创建者结束时永久置位，entries/uncached都由原scope回收。
# 类用途: 只在一个请求的创建线程里保存少量连接，不是永久连接池。
@dataclass
class _ConnectionScope:
    pid: int = field(default_factory=os.getpid)
    thread_id: int = field(default_factory=threading.get_ident)
    thread: threading.Thread = field(default_factory=threading.current_thread)
    closed: bool = field(default=False, init=False)
    owner: Path | None = None
    roots: frozenset[Path] = frozenset()
    pressure: Path | None = None
    entries: OrderedDict[_ScopeKey, _ConnectionEntry] = field(default_factory=OrderedDict)
    # 同线程嵌套借用只能短开。空闲项仅记录停放键，不持裸连接。
    reads: OrderedDict[tuple, _ReadSlot] = field(default_factory=OrderedDict)
    directories: OrderedDict[tuple, os.stat_result] = field(default_factory=OrderedDict)
    uncached: dict[int, sqlite3.Connection] = field(default_factory=dict, init=False)

    def remember_directory(self, key, info):
        self.directories[key] = info
        self.directories.move_to_end(key)
        if len(self.directories) > _SQLITE_SCOPE_MAX_CONNECTIONS_COUNT:
            self.directories.popitem(last=False)


_SQLITE_ACTIVE_SCOPE: ContextVar[_ConnectionScope | None] = ContextVar("sqlite_connection_scope", default=None)
# S3-11a：正在以可跨线程停放方式打开的库路径；只在 _shared_connector 调用原工厂期间设置，只对同一路径的
#   connect_projection_sqlite 生效（check_same_thread=False + 可跟踪游标），其余打开不受影响。
_SHAREABLE_OPEN: ContextVar[Path | None] = ContextVar("sqlite_shareable_open", default=None)


# LLM: PID、Thread对象与closed共同证明作用域有效；fork、线程标识复用或复制的过期Context都不能访问缓存。
# 函数用途: 判断当前执行者是不是这个连接作用域的真正创建者。
def _scope_owned(scope: _ConnectionScope) -> bool:
    return (not scope.closed and scope.pid == os.getpid() and scope.thread_id == threading.get_ident()
            and scope.thread is threading.current_thread())


# LLM: 未启用/跨线程/fork 保持标准库连接；可复用连接才跟踪游标，工厂不决定业务权限。
# 函数用途: 让原连接入口选择具有语句清理能力的标准库子类。
def sqlite_connection_factory() -> type[sqlite3.Connection]:
    scope = _SQLITE_ACTIVE_SCOPE.get()
    return TrackedSQLiteConnection if scope is not None and _scope_owned(scope) else sqlite3.Connection


# LLM: 单项退役的普通 close 错误继续沿旧语义忽略；中断向上传播，全 scope 关闭另行收集全部 BaseException。
# 函数用途: 安全尝试关闭已退役的连接。
def _close_connection(conn: sqlite3.Connection) -> None:
    try:
        close_runtime_connection(conn)
    except Exception:  # noqa: BLE001 清理失败不得阻止其它连接回收
        pass


# LLM: 有业务/先前清理异常时继续完成清理但不替换原异常对象；无原异常的中断必须传播，不能吞停止。
# 函数用途: 执行清理，并保持异常发生的先后顺序。
def _cleanup_preserving_error(cleanup: Callable[[], None], original: BaseException | None) -> None:
    try:
        cleanup()
    except BaseException:
        if original is None:
            raise


# LLM: 先摘缓存后关闭，归还失败/文件换代都不能再次借出此项；无数据库业务写入。
# 函数用途: 退役一个失效或清理失败的缓存连接。
def _discard_entry(scope: _ConnectionScope, key: _ScopeKey) -> None:
    entry = scope.entries.pop(key)
    mark_runtime_connection_idle(entry.conn, True)
    _close_connection(entry.conn)


# LLM: 库在同一作用域内从另一条路径移来时，源路径旧 WAL 连接也须先退出；只清理空闲项，不碰在用事务。
# 函数用途: 新开连接前退役其它已移动/替换的缓存，避免同一 inode 同时使用两个 WAL 文件名。
def evict_idle_scope_connection(path: Path | None) -> bool:
    """压力只回收当前创建线程的同车道闲置项；其它作用域仍由原所有者回收。"""
    scope = _SQLITE_ACTIVE_SCOPE.get()
    if scope is None or not _scope_owned(scope) or sqlite_pool.capacity_class() != "ordinary":
        return False
    for key, entry in scope.entries.items():
        if not entry.in_use and (path is None or key[2] == path):
            _discard_entry(scope, key)
            return True
    return False


# LLM: S3-3：模型调用、工具等待等长等待之前调用。只退役本线程作用域里的闲置缓存项（归还时已回滚、关游标，没有
#   未结束事务）；在用项和其它线程的作用域都不碰。代价是等待之后按需重开，作用域本身照常存活。
#   S3-11a：可停放的闲置项交回跨线程停放栈（别的线程可借、受压时最先回收），其余照旧物理关闭。
# 函数用途: 长等待前把本线程作用域缓存的空闲连接停放或还给进程额度，返回摘下的条数。
def release_idle_scope_connections() -> int:
    wakeup = current_sqlite_wakeup()
    if wakeup is not None:
        wakeup.forget()  # 等待可能很长，回来以后库文件要重新看
    scope = _SQLITE_ACTIVE_SCOPE.get()
    if scope is None or not _scope_owned(scope):
        return 0
    released = 0
    for key, slot in tuple(scope.reads.items()):
        if not slot.active:
            del scope.reads[key]
            discard_projection_reader(slot.parked)
            released += 1
    for key, entry in tuple(scope.entries.items()):
        if not entry.in_use:
            _park_entry(scope, key)
            released += 1
    return released


# LLM: S3-11a：闲置项（归还时已回滚、关游标、核过身份）可停放的交回跨线程停放栈，别的线程等待期间就能借用；
#   不可停放的照旧物理关闭。普通关闭错误沿 _close_connection 的语义忽略，中断照常上抛。
# 函数用途: 从作用域摘下一条闲置项并停放或关闭。
def _park_entry(scope: _ConnectionScope, key: _ScopeKey) -> None:
    entry = scope.entries.pop(key)
    mark_runtime_connection_idle(entry.conn, True)
    try:
        park_runtime_connection(entry.conn)
    except Exception:  # noqa: BLE001 清理失败不得阻止其它连接回收
        pass


# 函数用途: 取得库文件的设备号和 inode，供替换、清理后的连接失效判定；文件不见或不可读不能当作旧连接仍可用。
def _scope_identity(key: _ScopeKey) -> tuple | None:
    if not isinstance(key, _BudgetedKey):
        return file_identity_this_wakeup(key[2])
    try:
        root, db = key.path.parent.lstat(), key.path.lstat()
    except OSError:
        return None
    if stat.S_ISDIR(root.st_mode) and stat.S_ISREG(db.st_mode) and db.st_nlink == 1:
        return root.st_dev, root.st_ino, db.st_dev, db.st_ino
    return None


def _retire_stale_entries(scope: _ConnectionScope) -> None:
    for key, entry in tuple(scope.entries.items()):
        if not entry.in_use and _scope_identity(key) != entry.file_identity:
            _discard_entry(scope, key)


# LLM: 只借空闲且 inode 未变的项；新连接归原工厂设 PRAGMA，容量满（本作用域或进程级预算）或同库正在用时退回短连接。
# 函数用途: 找到或建立本作用域可独占借用的缓存项。
def _acquire_entry(
    scope: _ConnectionScope,
    key: _ScopeKey,
    connect: Callable[[], sqlite3.Connection],
    *,
    verified_identity: tuple[int, int] | None = None,
) -> _ConnectionEntry | None:
    entry = scope.entries.get(key)
    if entry is not None and entry.in_use:
        return None
    if entry is not None and (
        (verified_identity is not None and entry.file_identity == verified_identity)
        or _scope_identity(key) == entry.file_identity
    ):
        entry.in_use = True
        mark_runtime_connection_idle(entry.conn, False)
        return entry
    if entry is not None:
        _discard_entry(scope, key)
    _retire_stale_entries(scope)
    limit = _SQLITE_SCOPE_MAX_CONNECTIONS_COUNT
    if scope.owner is not None:
        limit = min(limit, sqlite_pool._REGISTRY.owner_share(scope.owner))
    if len(scope.entries) + len(scope.reads) >= limit:
        return None
    if not sqlite_pool.sqlite_cache_has_room(key[2]):
        # 车道内可能正持业务锁或有很短的到期预算：只留一笔需求，片后异步清退。
        if scope.owner is not None:
            if isinstance(key, _BudgetedKey):
                scope.pressure = key.path
            return None
        # 关闭最后一条连接可能触发 WAL 检查点，短于常规准入上限的借用不为缓存付出这次同步 I/O。
        if (not isinstance(key, _GuardedKey) or key.read_only or key.shared not in (None, RUNTIME_PARKED_TAG)
                or (key.timeout is not None and key.timeout < sqlite_pool.SQLITE_POOLED_CAPACITY_WAIT_SECONDS)
                or not sqlite_pool.reclaim_scope_cache_slot(key[2])):
            return None
    before = _scope_identity(key)
    conn = connect()
    after = _scope_identity(key)
    if after is None or (before is not None and before != after):
        _close_connection(conn)
        if isinstance(key, _BudgetedKey):
            raise BlockingIOError("owner SQLite file changed during open")
        return None
    # 预算直连在打开时已取票，不能再经运行库代次门重复预约。
    cacheable = conn._capacity_ticket.offer_cache() if isinstance(key, _BudgetedKey) else offer_runtime_connection_cache(conn)
    entry = _ConnectionEntry(conn, after, cacheable=cacheable)
    scope.entries[key] = entry
    mark_runtime_connection_idle(conn, False,
        lambda: scope.entries.pop(key, None) if scope.entries.get(key) is entry else None)
    return entry


# LLM: 归还也先核 PID/Thread；非创建者只结束本地借用，不能操作继承连接或把创建者缓存改为空闲。
#   原线程正常归还不提交，先前中断不能被退役 close 的后续中断覆盖。
# 函数用途: 回滚遗留事务后标为空闲，失败连接永不复用。
def _release_entry(scope: _ConnectionScope, key: _ScopeKey, entry: _ConnectionEntry,
                   *, error: BaseException | None = None,
                   verified_identity: tuple[int, int] | None = None) -> None:
    if not _scope_owned(scope):
        return
    try:
        if entry.conn.in_transaction:
            entry.conn.rollback()
        if not entry.cacheable or not isinstance(entry.conn, TrackedSQLiteConnection):
            _discard_entry(scope, key)
            return
        # 业务捕获的语句错误也不能洗掉物理连接的失效事实。普通业务 ValueError
        # 若回滚成功仍可复用，保留既有事务契约；SQLite 异常/中断则保守退役。
        if (getattr(entry.conn, "_lease_error", None) is not None or isinstance(error, sqlite3.Error)
                or (error is not None and (isinstance(key[3], tuple) or not isinstance(error, Exception)))):
            _discard_entry(scope, key)
            return
        entry.conn.close_lease_cursors()
        if isinstance(key, _BudgetedKey):
            entry.conn.set_trace_callback(None)
            entry.conn.text_factory = str
            if entry.conn.isolation_level is not None:
                _discard_entry(scope, key)
                return
        identity_ok = (
            verified_identity is not None and entry.file_identity == verified_identity
        ) or _scope_identity(key) == entry.file_identity
        if not identity_ok or runtime_db_recovery_pending(key[2]):
            _discard_entry(scope, key)
            return
        entry.in_use = False
        scope.entries.move_to_end(key)
        mark_runtime_connection_idle(entry.conn, True)
    except Exception as cleanup_error:  # noqa: BLE001 退役坏连接，不覆盖原业务结果
        if sqlite_error_details(cleanup_error).get("category") == "structural":
            if error is not None:
                object.__setattr__(error, "sqlite_cleanup_error", cleanup_error)
            # 即使随后 close 再中断，也保住最早的结构错误；正文有首因时外层
            # 仍抛原对象，其结构化 cleanup_error 可供同一错误诊断口读取。
            _cleanup_preserving_error(lambda: _discard_entry(scope, key), cleanup_error)
            raise
        _discard_entry(scope, key)
    except BaseException as exc:
        _cleanup_preserving_error(lambda: _discard_entry(scope, key), exc)
        raise


# LLM: 只由创建者清理；先永久关闭scope并摘除全部登记，再记首个BaseException继续关闭，使未归还lease也立刻过期且不提交。
#   S3-11a：已归还的闲置项改为停放（不可停放的由 park_runtime_connection 照旧物理关闭）；在用项与溢出短连接仍关闭。
# 函数用途: 请求结束时回收本次所有连接，包括在其它线程结束租期但尚未关闭的短连接。
def _close_scope(scope: _ConnectionScope) -> None:
    if not _scope_owned(scope):
        return
    scope.closed = True
    # S3-11a：已归还的闲置项可停放给别的线程复用；仍在借出的项与溢出短连接照旧物理关闭（租期已随 closed 失效）。
    idle = {id(entry.conn) for entry in scope.entries.values() if not entry.in_use}
    connections = tuple(entry.conn for entry in scope.entries.values()) + tuple(scope.uncached.values())
    scope.entries.clear()
    scope.uncached.clear()
    readers = tuple(scope.reads.values())
    scope.reads.clear()
    scope.directories.clear()
    first_error = None
    for conn in (*connections, *readers):
        try:
            if isinstance(conn, _ReadSlot):
                discard_projection_reader(conn.parked)
                continue
            mark_runtime_connection_idle(conn, True)
            if id(conn) in idle:
                park_runtime_connection(conn)
            else:
                close_runtime_connection(conn)
        except BaseException as exc:
            first_error = exc if first_error is None else first_error
    if first_error is not None:
        raise first_error


# LLM: 即使清理被中断也必须还原外层 Context，避免后续请求误继承已退役作用域。
# 函数用途: 关闭本次缓存，并无条件恢复进入前的作用域绑定。
def _finish_scope(scope: _ConnectionScope | None, token: Token) -> None:
    try:
        if scope is not None:
            _close_scope(scope)
    finally:
        _SQLITE_ACTIVE_SCOPE.reset(token)


# LLM: 显式 enabled 是唯一启用事实；无条件恢复 Context，已有业务异常不能被关闭中断替换，默认不缓存。
# 函数用途: 为一个请求声明连接寿命边界。
@contextmanager
def sqlite_connection_scope(enabled: bool = False) -> Iterator[None]:
    """请求或续作片段退出时，同时丢弃本次恢复意图观测。"""
    with sqlite_wakeup(enabled), _connection_scope(enabled):
        yield


@contextmanager
def _connection_scope(enabled: bool) -> Iterator[None]:
    scope = _ConnectionScope() if enabled else None
    token = _SQLITE_ACTIVE_SCOPE.set(scope)
    # 显式关闭复用的离线检查不能借到外层车道的读连接。
    lane_token = None if enabled else _LANE_READ_SCOPE.set(None)
    body_error = None
    try:
        yield
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        if lane_token is not None:
            _LANE_READ_SCOPE.reset(lane_token)
        _cleanup_preserving_error(lambda: _finish_scope(scope, token), body_error)


# LLM: S3-10：跨线程恢复的执行体（停泊后续作的一轮）带着首片复制的 Context，里面的连接作用域属于首片线程、停泊时已关闭，
#   沿用它只能每次新开短连接。恢复时取调用线程此刻的作用域带进去，离开时还原；只换本次调用期间的绑定，不转移所有权。
# 函数用途: 返回当前 Context 绑定的连接作用域（可能为空、已关闭或属于别的线程），供 adopt_connection_scope 带入另一个 Context。
def current_connection_scope() -> _ConnectionScope | None:
    return _SQLITE_ACTIVE_SCOPE.get()


# 函数用途: 在本段执行期间把连接作用域绑定为调用方给出的那个，退出时还原原绑定。
@contextmanager
def adopt_connection_scope(scope: _ConnectionScope | None) -> Iterator[None]:
    token = _SQLITE_ACTIVE_SCOPE.set(scope)
    try:
        yield
    finally:
        _SQLITE_ACTIVE_SCOPE.reset(token)


# LLM: 本线程已有有效作用域时只并入（寿命与清理仍归原创建者），否则为本段新开并在退出时回收；不跨线程、不持事务。
# 函数用途: 让一次工具领取→执行→结算或一次调用记账共用同一条物理连接。
@contextmanager
def sqlite_connection_reuse() -> Iterator[None]:
    scope = _SQLITE_ACTIVE_SCOPE.get()
    if scope is not None and _scope_owned(scope):
        yield
        return
    with sqlite_connection_scope(True):
        yield


# 常驻车道只延长投影读连接的寿命，不能把普通写连接和冷用户的运行库留到停机。
_LANE_READ_SCOPE: ContextVar[_ConnectionScope | None] = ContextVar("sqlite_lane_read_scope", default=None)


@contextmanager
def sqlite_request_scope():
    if os.name == "posix":
        with sqlite_connection_reuse():
            yield
    else:
        yield


@contextmanager
def sqlite_lane_read_scope():
    if os.name != "posix" or current_projection_scope() is not None:
        yield
        return
    scope = _ConnectionScope()
    token = _LANE_READ_SCOPE.set(scope)
    try:
        yield
    finally:
        _LANE_READ_SCOPE.reset(token)
        _close_scope(scope)


def current_projection_scope() -> _ConnectionScope | None:
    scope = _SQLITE_ACTIVE_SCOPE.get()
    if scope is not None and _scope_owned(scope):
        return scope
    scope = _LANE_READ_SCOPE.get()
    return scope if scope is not None and _scope_owned(scope) else None


# LLM: 60TUI-W1：只读本线程 Context 与作用域所有权，不建作用域、不碰连接；复制来的他线程作用域不算自有（同 _scope_owned）。
# 函数用途: 判断当前线程是否已持有仍有效的自有连接作用域（有则借用并入原缓存项，不必另找停放连接）。
def owns_connection_scope() -> bool:
    scope = _SQLITE_ACTIVE_SCOPE.get()
    return scope is not None and _scope_owned(scope)


# LLM: 60TUI-W1：_SHAREABLE_OPEN 只在 _shared_connector 调用开启方工厂期间置位、只指一条路径；运行库工厂据此决定这次物理
#   打开是否用可跟踪游标并允许异线程独占借用（与 connect_projection_sqlite 的 shareable 判定同口径）。
# 函数用途: 判断此刻是否正在以可停放方式打开该库。
def shareable_open_requested(path) -> bool:
    return _SHAREABLE_OPEN.get() == Path(os.path.abspath(path))


# LLM: 未启用、容量满、同库在用或跨线程均由原工厂开关连接；不自动提交业务事务。
# 函数用途: 管理不能缓存的单次短连接。
@contextmanager
def _short_connection(connect: Callable[[], sqlite3.Connection]) -> Iterator[sqlite3.Connection]:
    conn = connect()
    original = None
    try:
        yield conn
    except BaseException as error:
        original = error
        raise
    finally:
        mark_runtime_connection_idle(conn, True)
        _cleanup_preserving_error(lambda: close_runtime_connection(conn), original)


# LLM: 租期在归还前失效，行工厂仅原创建者恢复；失效清理不覆盖业务异常，不执行SQL。
# 函数用途: 给一次启用复用的借用建立并结束独立访问身份。
@contextmanager
def _leased_connection(conn: sqlite3.Connection, scope: _ConnectionScope) -> Iterator[SQLiteConnectionLease]:
    lease = SQLiteConnectionLease(conn, lambda: _scope_owned(scope))
    body_error = None
    try:
        yield lease
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        _cleanup_preserving_error(lease._invalidate, body_error)


# LLM: 非创建者不摘原线程登记、不维护SQLite；归还租期已失效，物理回收留给创建者退出scope。原线程先摘后关避免重复回收。
#   S3-11a：park 为真（借用正常结束）时可停放的连接交回停放栈，否则物理关闭。
# 函数用途: 原线程立即关闭或停放正常归还的非缓存连接，异地归还保持创建者的回收记录。
def _release_uncached_connection(scope: _ConnectionScope, conn: sqlite3.Connection, *, park: bool = False) -> None:
    if not _scope_owned(scope):
        return
    if scope.uncached.pop(id(conn), None) is not None:
        mark_runtime_connection_idle(conn, True)
        if park:
            park_runtime_connection(conn)
        else:
            close_runtime_connection(conn)


# LLM: 嵌套/溢出不是缓存但仍归创建者scope管理；交租期前登记强引用，异地只失效访问层，关闭中断不覆盖原异常。
# 函数用途: 管理不能复用的短连接，防止异地归还后遗留写锁；默认关闭分支不走此入口。
@contextmanager
def _uncached_scope_connection(scope: _ConnectionScope, connect: Callable[[], sqlite3.Connection]) -> Iterator[SQLiteConnectionLease]:
    conn = connect()
    scope.uncached[id(conn)] = conn
    body_error = None
    try:
        with _leased_connection(conn, scope) as lease:
            yield lease
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        # S3-11a：正常结束的溢出借用可停放（停放前照样复位与核对），异常结束一律物理关闭。
        _cleanup_preserving_error(lambda: _release_uncached_connection(scope, conn, park=body_error is None), body_error)


# LLM: 启用时缓存和溢出连接都包租期，缓存归还先失效且不覆盖业务异常，默认关闭短连接不改变。
# 函数用途: 先结束访问层，再归还物理连接或关闭溢出的短连接。
@contextmanager
def _scope_connection(
    scope: _ConnectionScope,
    key: _ScopeKey,
    connect: Callable[[], sqlite3.Connection],
    *,
    verified_identity: tuple[int, int] | None = None,
) -> Iterator[SQLiteConnectionLease]:
    entry = _acquire_entry(scope, key, connect, verified_identity=verified_identity)
    if entry is None:
        with _uncached_scope_connection(scope, connect) as lease:
            yield lease
        return
    body_error = None
    try:
        with _leased_connection(entry.conn, scope) as lease:
            yield lease
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        _cleanup_preserving_error(
            lambda: _release_entry(scope, key, entry, error=body_error, verified_identity=verified_identity),
            body_error,
        )


# LLM: 头探针只在这次物理打开里做一次（S3-2）；S3-11a 的可停放打开只由 _SHAREABLE_OPEN 指明同一路径时生效，
#   预算直连（budgeted=True）从不可停放。打开失败照旧关闭并把未关连接挂在异常上。
# 函数用途: 打开投影库连接并在任何 SQL 之前核对文件头。
def connect_projection_sqlite(path, *, read_only=False, timeout=5, budgeted=False, reusable=False):
    """只在原连接FD借读固定格式头；任何SQL前识别NOTADB，不让SQLite先改SHM。

    POSIX不能为此另开关DB FD（会释放同进程SQLite record locks）；Windows句柄锁无此限制。
    作用域/代次门工厂里的调用已由外层预约额度；直接调用方传 budgeted=True 计入统一额度（S3-4b）。
    S3-10h：reusable=True 声明这条连接可留在自有作用域里复用。作用域缓存命中时不再调用开启方的工厂，所以只有
    工厂里的设置固定不变、每次借用的事务与 PRAGMA 都在借用处执行的开启方才能声明；工厂里做逐次借用工作的
    （BEGIN、按期限的 busy_timeout、按调用切换日志模式）不声明，仍用标准库连接，归还即丢弃。
    S3-11b：逐次借用的工作可以移进 scoped_connection 的 prepare（每次借用都在 yield 之前执行），开启方随后即可声明。
    """
    from .sqlite_probe import _opened_sqlite_header, lowest_free_descriptor

    path = Path(path).absolute()
    address = path.as_uri() + ('?mode=ro' if read_only else '?mode=rw')
    # S3-10e：本线程有自有作用域时用可跟踪游标的连接类，归还后才能留在作用域里复用（原先一律标准库连接，
    #   作用域归还时总被丢弃，每次读写投影都新开一次、再借读一次库头）；无作用域时仍是标准库连接。
    # S3-10h：只对声明 reusable 的开启方这样做，其余开启方仍用标准库连接（见上）。
    # S3-11a：可停放打开（只对 _shared_connector 指明的这一路径）用可跟踪游标且允许异线程独占借用；借出由停放栈保证独占。
    shareable = not budgeted and _SHAREABLE_OPEN.get() == Path(os.path.abspath(path))
    factory = (TrackedSQLiteConnection if shareable
               else sqlite_connection_factory() if reusable else sqlite3.Connection)
    # 停放的连接换线程用，不能留语句缓存：别的线程把一条语句挤出缓存或关掉连接时，若建它的线程正在运行，就要由它来释放。
    #   那条线程得等这条连接空出来；它若正拿着同库写锁，双方互等满一个 busy 时限（30 秒），库文件也没有随 close 立刻关掉。
    options = {'check_same_thread': False, 'cached_statements': 0} if shareable else {}
    # T4-10：可停放打开在原生打开之前（外层代次门已持 SH）取一次库与代次锁身份，标记可停放时与那一刻比对。
    birth = parked_runtime_facts(path) if shareable else None
    near = lowest_free_descriptor()
    conn = (sqlite_pool.open_budgeted_sqlite(path, address, uri=True, timeout=timeout, factory=factory) if budgeted
            else sqlite3.connect(address, uri=True, timeout=timeout, factory=factory, **options))
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('sqlite_projection_file_unverified')
        if info.st_size:
            if os.name == 'nt':
                with path.open('rb') as reader:
                    header = reader.read(16)
            else:
                header = _opened_sqlite_header(path, near=near)
            if not header:
                raise RuntimeDatabaseDeferred('sqlite_projection_header_probe_unavailable')
            if header[:16] != b'SQLite format 3\0':
                error = sqlite3.DatabaseError('projection SQLite header is invalid')
                error.sqlite_errorcode = sqlite3.SQLITE_NOTADB
                error.sqlite_errorname = 'SQLITE_NOTADB'
                raise error
        if shareable:
            conn._cross_thread_shareable = True
            conn._shareable_facts = birth
        return conn
    except BaseException as error:
        try:
            conn.close()
        except BaseException as cleanup:
            error.sqlite_cleanup_error = cleanup
            error.sqlite_unclosed_factory_connection = conn
        raise


# 类用途: 把原生损坏码绑到报错的那一代，等事务和连接都退出后再换库。
class DamagedProjection(sqlite3.DatabaseError):
    # 函数用途: 保留开库时已有的身份和原始报错，不在出错后猜它开过哪个文件。
    def __init__(self, path, info, error):
        super().__init__(str(error))
        self.path = path
        self.identity = info.st_dev, info.st_ino
        self.error = error


# 函数用途: 代次门的拒绝也可能带损坏码，不能据此换库。
def sqlite_reported_damage(error: sqlite3.DatabaseError) -> bool:
    return (not isinstance(error, RuntimeDatabaseDeferred)
            and sqlite_error_details(error)["sqlite_primary_code"] in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB))


# 函数用途: 仅 SQLite 自己报库坏时禁止关库合并日志，其他错误交还原调用者。
def raise_projection_damage(path, info, error, conn=None):
    if info is None or not sqlite_reported_damage(error):
        raise error
    if conn is not None:
        suppress_close_checkpoint(conn._target if isinstance(conn, SQLiteConnectionLease) else conn)
    raise DamagedProjection(path, info, error) from error


# 函数用途: 排队前先清掉本线程同一代的闲置读写连接，免得前面的人无法排空。
def _retire_damaged_projection(path, identity):
    scope = current_connection_scope()
    if scope is not None and _scope_owned(scope):
        for key, entry in tuple(scope.entries.items()):
            if key[2] == path and not entry.in_use and entry.file_identity[-2:] == identity:
                suppress_close_checkpoint(entry.conn)
                _discard_entry(scope, key)


def rebuild_damaged_projection(path: Path, error: BaseException, rebuild_projection, *, keep_empty_source=False,
                               expected_identity: tuple[int, int] | None = None, initialize_projection=None) -> Path | None:
    """结构损坏的可重建投影先保全四文件，再发表空库，由调用方按规范来源重放；恢复不了时沿 error 报告原因。"""
    from .sqlite_recovery import recover_sqlite_database

    if expected_identity is None:
        request_runtime_db_recovery(path, reason="sqlite_structural_error")
    if expected_identity is not None:
        _retire_damaged_projection(path, expected_identity)
        report = recover_sqlite_database(path, automatic=True, rebuild_projection=rebuild_projection,
                                         expected_identity=expected_identity, initialize_projection=initialize_projection)
    elif keep_empty_source:
        report = recover_sqlite_database(path, automatic=True, rebuild_projection=rebuild_projection,
                                         keep_empty_source=True)
    else:
        report = recover_sqlite_database(path, automatic=True, rebuild_projection=rebuild_projection)
    if report['status'] not in {'healthy', 'recovered', 'superseded'}:
        deferred = RuntimeDatabaseDeferred(str(report.get('reason', report['status'])))
        deferred.sqlite_recovery = report
        raise deferred from error
    if expected_identity is not None and report['status'] == 'recovered':
        return path.with_name(report['backup'])
    if expected_identity is not None and report['status'] == 'healthy':
        # 回调也可能操作别的库，本库无损就保留原错误。
        raise error
    return None


# LLM: 结构错误只对可重建写投影在 yield 之前恢复重试一次；shared（S3-11a）只改变物理连接的去向（停放复用），
#   不改变准入、代次门与错误分型。S3-11b：prepare 算作打开的一部分，每次借用（新开、作用域命中、停放借出）都在
#   yield 之前执行；它的结构错误与工厂里的一样先恢复再重借一次，工厂这次已恢复过的不再恢复。
# 函数用途: 在代次门与作用域缓存之下借用一条投影/运行库连接。
@contextmanager
def scoped_connection(path: Path, read_only: bool, connect: Callable[[], sqlite3.Connection],
                      *, rebuild_projection=False, admission_wait_seconds=None, shared=None,
                      prepare=None, database_deadline: float | None = None, scope_tag=None) -> Iterator[sqlite3.Connection]:
    """每条物理连接只登记一次代次门；可重建投影显式提供canonical来源身份回调。

    回调缺失/返回假值不准建空候选；普通权威数据库仍必须证明全部记录无损。
    S3 复审 D-P1-6：admission_wait_seconds 是新开连接时容量准入的等待上限，调用方按自己给 SQLite 的忙等上限传
    （timeout=0 的非阻塞打开传 0）；不传时沿用 guarded_runtime_connect 的默认上限。
    database_deadline 是同库有进展时的排队截止，重建前后共用。
    S3-11a：shared 是开启方标签（常量）。给出时物理连接归还后停放到跨线程停放栈，按 (库, 只读与否, 标签) 复用；
    只给每次借用的事务/PRAGMA 都在借用处设置、且工厂超时固定的开启方使用。
    S3-11b：prepare(conn) 放每次借用的工作（按本次期限的 busy_timeout、读事务、按次的安装核对）。工厂只做固定设置，
    复用的连接也照样经过 prepare，等价于每次新开；prepare 失败时这条连接按借用失败退役，不会被缓存或停放。
    """
    recovery_pending = runtime_db_recovery_pending(path)
    recovery_clear = not recovery_pending
    if (not read_only and recovery_pending and runtime_db_corruption_recovery_pending(path)
            and not runtime_db_exclusive_owned(path)):
        from .sqlite_recovery import recover_sqlite_database

        report = recover_sqlite_database(path, automatic=True, rebuild_projection=rebuild_projection)
        if report['status'] not in {'healthy', 'recovered', 'superseded'}:
            error = RuntimeDatabaseDeferred(str(report.get('reason', report['status'])))
            error.sqlite_recovery = report
            raise error
        recovery_clear = False
    rebuilt = False

    def rebuildable(error):
        return not read_only and rebuild_projection and sqlite_error_details(error).get("category") == "structural"

    def rebuild(error):
        nonlocal rebuilt
        rebuild_damaged_projection(path, error, rebuild_projection)
        rebuilt = True

    def guarded_connect():
        try:
            return guarded_runtime_connect(path, connect, admission_wait_seconds=admission_wait_seconds,
                                           database_deadline=database_deadline)
        except BaseException as error:
            # 只重试打开前的可重建定位投影；yield后的业务事务从不自动重放。
            if not rebuildable(error):
                raise
            rebuild(error)
            return guarded_runtime_connect(path, connect, admission_wait_seconds=admission_wait_seconds,
                                           database_deadline=database_deadline)

    def borrow(checked: bool = False):
        return scoped_guarded_connection(path, read_only, guarded_connect, shared=shared,
                                         prepare=prepare, admission_wait_seconds=admission_wait_seconds,
                                         _recovery_checked=checked, scope_tag=scope_tag)

    if prepare is None:
        with borrow(recovery_clear) as conn:
            yield conn
        return
    with ExitStack() as stack:
        try:
            conn = stack.enter_context(borrow(recovery_clear))
        except BaseException as error:
            if rebuilt or not rebuildable(error):
                raise
            rebuild(error)
            conn = stack.enter_context(borrow(False))
        yield conn


# LLM: S3-11a：先借停放栈里同键的连接（借出时已核身份与代次）；没有才在 shareable 标记下调用原工厂新开，
#   开好后绑定可停放事实。工厂不经 connect_projection_sqlite（连接不是 shareable）时，连接照旧线程私有、归还即关闭。
#   T4-10：绑定时与原生打开之前取的身份比对（connect_projection_sqlite 记在连接上），不同就不标可停放。
#   T8-01：原位覆写不换 inode，身份核对看不出来；停放连接的页缓存与 WAL 还在，SQL 要到 yield 之后读到未缓存页才报错，
#   绕过可重建投影在 yield 之前的恢复重借。所以借出后先按 S3-2 再借读一次库头；不符就关掉它并退役该库全部停放连接，
#   关闭都不做 checkpoint（否则最后一条连接关闭时会把 WAL 写进损坏的主文件、改掉坏库头，新开反而探不出来），
#   然后改走下面的新开：新开再探库头，结构错误照旧进恢复，损坏字节与 WAL 原样进备份。
# 函数用途: 返回"先复用、后新开"的连接工厂，作用域与短连接路径共用。
def _shared_connector(path: Path, read_only: bool, tag, connect: Callable[[], sqlite3.Connection],
                      *, park_new: bool = True) -> Callable[[], sqlite3.Connection]:
    """park_new 为假时是后台来看一眼：先借停放的，借不到就新开；刚答过这个人才把新开的也停放着，否则用完即关，不给冷用户留连接。"""
    key = (path, read_only, tag)

    def shared_connect() -> sqlite3.Connection:
        conn = checkout_parked_runtime_connection(key, renew=park_new)
        if conn is not None:
            if _parked_header_intact(conn, path, near=conn._header_fd_near):
                return conn
            suppress_close_checkpoint(conn)
            close_runtime_connection(conn)
            retire_parked_runtime_connections(path, damaged=True)
        served_at = None if park_new else runtime_connection_served_at(path)
        if not park_new and served_at is None:
            return connect()
        token = _SHAREABLE_OPEN.set(path)
        try:
            conn = connect()
        finally:
            _SHAREABLE_OPEN.reset(token)
        if getattr(conn, "_cross_thread_shareable", False):
            mark_runtime_connection_shareable(conn, key, opened_facts=conn._shareable_facts, idle_from=served_at)
        return conn

    return shared_connect


# LLM: T8-01：与 connect_projection_sqlite 同一判定（S3-2）——普通单链接文件；非空时头 16 字节须是 SQLite 格式。
#   POSIX 借已借出连接自己的库 FD 读（不能另开关库 FD，会释放同进程 SQLite 的记录锁），Windows 直接读。读不到头、
#   文件不对都按不完好处理，调用方改走会重新探头的新开路径。
# 函数用途: 判断一条刚借出的停放连接背后的库文件仍是 SQLite 格式。
def _parked_header_intact(conn: TrackedSQLiteConnection, path: Path, *, near: int | None = None) -> bool:
    from .sqlite_probe import _opened_sqlite_header

    wakeup, seen = current_sqlite_wakeup(), ("header", path)
    if wakeup is not None and seen in wakeup.checked:
        return True
    info = database_file(path)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return False
    # WAL 库的主文件只在合并日志时才写：大小、时间和上次核对过时一样，而且那时已经放稳，库头就还是那一个。
    written = info.st_size, info.st_mtime_ns, info.st_ctime_ns
    if info.st_size and conn._header_seen != written:
        try:
            if os.name == 'nt':
                with path.open('rb') as reader:
                    header = reader.read(16)
            else:
                header = _opened_sqlite_header(path, near=near, info=info)
        except OSError:  # keep: 读不到库头就当作坏了，关掉这条连接走新开，新开会再核对一遍并报出真正的错误
            return False
        if header[:16] != b'SQLite format 3\0':
            return False
        if cache_entry_trustworthy(max(info.st_mtime_ns, info.st_ctime_ns)):
            conn._header_seen = written
    if wakeup is not None:
        wakeup.checked.add(seen)
    return True


# LLM: T4-10/T4-11：借用方判定本次借用失败（prepare 失败、借用后发现库已被替换）时调用。可跟踪连接记一次租期错误：
#   作用域归还时丢弃，停放前复位核对不过而物理关闭；标准库连接本来归还即关闭。经访问层执行的语句错误访问层已记过，
#   这里不重复记（结构错误只登记一次损坏）。租期访问层不暴露方法，记录落在它背后的物理连接上。不做 IO，自身不抛异常。
# 函数用途: 把一次借用标为失败，使归还路径退役这条物理连接。
def retire_borrowed_connection(conn, error: BaseException) -> None:
    if isinstance(error, sqlite3.Error):
        return
    physical = getattr(conn, "_target", conn)
    recorder = getattr(physical, "record_lease_error", None)
    if callable(recorder):
        try:
            recorder(error)
        except Exception:  # noqa: BLE001 记录失败不能盖住借用方的原异常
            return


# LLM: S3-11b 契约：prepare 失败的这次借用按借用失败退役（不缓存、不停放），与异常类型无关。T4-11：作用域键第 4 项是
#   bool，非 sqlite3.Error 的普通异常（如插话索引的 ObservationIndexError）原先被当成业务异常，回滚后留在作用域里，
#   作用域结束时还会停放。
# 函数用途: 执行一次借用的 prepare，失败时把这条物理连接标为不可再用后原样上抛。
def _prepare_borrow(conn, prepare) -> None:
    try:
        prepare(conn)
    except BaseException as error:
        retire_borrowed_connection(conn, error)
        raise


# LLM: S3-11a：无作用域时的可停放借用。借用者只拿到租期访问层，归还后旧引用立即失效（异线程、异进程也拒绝）；
#   正常结束先失效租期再停放（复位、核对失败即物理关闭），异常结束一律物理关闭，清理不覆盖原异常。
# 函数用途: 借出一条可跨线程复用的连接，结束时停放或关闭。
@contextmanager
def _shared_short_connection(connect: Callable[[], sqlite3.Connection]) -> Iterator[SQLiteConnectionLease]:
    conn = connect()
    owner, pid = threading.current_thread(), os.getpid()
    lease = SQLiteConnectionLease(conn, lambda: threading.current_thread() is owner and os.getpid() == pid)
    original = None
    try:
        yield lease
    except BaseException as error:
        original = error
        raise
    finally:
        def finish() -> None:
            lease._invalidate()
            mark_runtime_connection_idle(conn, True)
            if original is None:
                park_runtime_connection(conn)
            else:
                close_runtime_connection(conn)
        _cleanup_preserving_error(finish, original)


def current_sqlite_owner() -> Path | None:
    scope = _SQLITE_ACTIVE_SCOPE.get()
    return scope.owner if scope is not None and _scope_owned(scope) else None


def _lane_owner_roots(root: Path) -> frozenset[Path]:
    from .verified_read_cache import resolve_directory_cached

    resolved = resolve_directory_cached(root) if os.name == "posix" and root.is_absolute() else root.resolve()
    if resolved.name == "scheduler":
        home = resolved.parent.parent if resolved.parent.name == "data" else resolved.parent
        return frozenset((root, resolved, home))
    return frozenset((root, resolved))


@contextmanager
def sqlite_owner_lane(root: Path | None):
    """调度拍内连续分片共用连接。其它 owner、线程或派生进程不继承物理租期。"""
    if not isinstance(root, Path):
        yield
        return
    if current_sqlite_owner() == root:
        scope = _SQLITE_ACTIVE_SCOPE.get()
        yield
    else:
        lane_roots = _lane_owner_roots(root)
        with sqlite_pool._REGISTRY.owner_lane(root), sqlite_connection_scope(True):
            scope = _SQLITE_ACTIVE_SCOPE.get()
            scope.owner = root
            scope.roots = lane_roots
            yield
    if scope.pressure is not None and scope.pid == os.getpid() and scope.thread is threading.current_thread():
        path, scope.pressure = scope.pressure, None
        sqlite_pool.schedule_owner_reclaim(path)


@contextmanager
def scoped_budgeted_connection(path: Path, kind: str, connect, *, prepare, shared_index=False,
                               owner_roots: tuple[Path, ...] = ()):
    """只复用调度车道内已明确分离模式的预算直连。关闭仍随车道，不跨线程停放。"""
    scope = _SQLITE_ACTIVE_SCOPE.get()
    owner = current_sqlite_owner()
    if (owner is None
            or (not shared_index and owner != path.parent and scope.roots.isdisjoint(owner_roots))
            or sqlite_pool.capacity_class() != "ordinary"):
        with closing(connect()) as conn:
            yield conn
        return
    key = _BudgetedKey(scope.pid, scope.thread_id, path, ("budgeted", kind))
    with _scope_connection(scope, key, connect) as conn:
        prepare(conn)
        yield conn


@contextmanager
def _step_readers():
    scope = _ConnectionScope()
    try:
        yield scope
    finally:
        _close_scope(scope)


@contextmanager
def step_budgeted_read(path: Path, connect, *, verify=None):
    """复用一步内同一文件的只读连接。核对身份、游标清理和回滚仍按每次借用执行。"""
    if not step_looks.in_step() or sqlite_pool.capacity_class() != "ordinary":
        with closing(connect()) as conn:
            yield conn
        return
    with step_looks.managed_once(_step_readers) as scope:
        if not _scope_owned(scope):
            with closing(connect()) as conn:
                yield conn
            return
        key = _BudgetedKey(scope.pid, scope.thread_id, path.absolute(), ("step_read",))
        if key in scope.entries and verify is not None:
            verify()
        with _scope_connection(scope, key, connect) as conn:
            yield conn


def _projection_slot(scope, key):
    slot = scope.reads.get(key)
    if slot is not None:
        return None if slot.active else slot
    limit = _SQLITE_SCOPE_MAX_CONNECTIONS_COUNT
    if scope.owner is not None:
        limit = min(limit, sqlite_pool._REGISTRY.owner_share(scope.owner))
    if len(scope.entries) + len(scope.reads) >= limit:
        for old_key, old in scope.reads.items():
            if not old.active:
                del scope.reads[old_key]
                discard_projection_reader(old.parked)
                break
        else:
            # 写项已占满但已经结束事务时，交还一条闲置项，避免此后每次读都重新开库。
            if scope.owner is not None or not evict_idle_scope_connection(None):
                return None
    # 只有网关的只读车道按路径、额度类别和打开模式共用。普通作用域仍有自己的唯一停放键。
    tag = (sqlite_lane_read_scope, *key[1:]) if scope is _LANE_READ_SCOPE.get() else object()
    slot = _ReadSlot((key[0], True, tag))
    retain_projection_reader(slot.parked)
    scope.reads[key] = slot
    return slot


@contextmanager
def _projection_lease(scope, key, slot, connect):
    slot.active = True
    scope.reads.move_to_end(key)
    try:
        with _uncached_scope_connection(scope, connect) as lease:
            yield lease
    finally:
        if _scope_owned(scope):
            slot.active = False


@contextmanager
def borrow_reused_projection_read(
    path: Path,
    *,
    generation: tuple,
    verify_before: Callable[[sqlite3.Connection], bool],
) -> Iterator[SQLiteConnectionLease | None]:
    """先从停放栈独占摘下，再核验。EX、额度清退与本线程只有一个能取走它。"""
    scope = current_projection_scope()
    key = path, sqlite_pool.capacity_class(), generation
    if scope is None or (key not in scope.reads and scope is not _LANE_READ_SCOPE.get()):
        yield None
        return
    # 跨车道只探测停放栈。缺代次门、immutable 等短读不能先占槽再逐出热连接。
    slot = scope.reads.get(key)
    if slot is not None and slot.active:
        yield None
        return
    parked = slot.parked if slot is not None else (path, True, (sqlite_lane_read_scope, *key[1:]))
    conn = checkout_parked_runtime_connection(parked)
    if conn is None:
        yield None
        return
    try:
        reusable = verify_before(conn)
        if reusable and slot is None:
            slot = _projection_slot(scope, key)
            reusable = slot is not None
    except BaseException as error:
        _cleanup_preserving_error(lambda: close_runtime_connection(conn), error)
        raise
    if not reusable:
        close_runtime_connection(conn)
        yield None
        return
    with _projection_lease(scope, key, slot, lambda: conn) as lease:
        yield lease


@contextmanager
def projection_writer_lease(path, *, timeout, opener, before_open=None):
    """只借现存写投影。各开启方隔离，按本次借用刷新忙等，提交仍由调用方控制。"""
    def connect():
        return connect_projection_sqlite(path, timeout=timeout, reusable=True)

    def guarded():
        if before_open is not None:
            before_open()
        return guarded_runtime_connect(path, connect, admission_wait_seconds=timeout)

    def prepare(db):
        db.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}").close()

    with scoped_guarded_connection(path, False, guarded, scope_tag=opener, prepare=prepare,
                                   admission_wait_seconds=timeout) as db:
        yield db


@contextmanager
def scoped_projection_read(path, connect, *, generation):
    """代次门已存在才复用。POSIX 使用可退役的独占租期，Windows 保留线程私有连接。"""
    scope = current_projection_scope()
    if generation is None or scope is None:
        with _short_connection(connect) as conn:
            yield conn
        return
    mode = sqlite_pool.capacity_class(), generation
    if os.name == "nt":
        key = scope.pid, scope.thread_id, path, ("projection_read", *mode)
        with _scope_connection(scope, key, connect) as conn:
            yield conn
        return
    key = path, *mode
    slot = _projection_slot(scope, key)
    if slot is None:
        with _uncached_scope_connection(scope, connect) as lease:
            yield lease
        return

    def open_reader():
        return connect_projection_reader(connect, slot.parked)

    with _projection_lease(scope, key, slot, open_reader) as lease:
        yield lease


# LLM: 恢复意图优先：有意图时先退役本线程闲置连接与该库全部停放连接再拒绝；shared 给出时作用域未命中与无作用域
#   借用都先查停放栈（S3-11a）。S3-11b：shared 给出时作用域键也带上开启方标签（与停放键一致），连接在作用域里也只回到
#   建它的开启方手里；prepare 在 yield 之前、同一错误区里对每次借用执行。结构错误照旧登记恢复意图。
# 函数用途: 为已有代次门的工厂选择作用域缓存、停放复用或短连接。
@contextmanager
def scoped_guarded_connection(path: Path, read_only: bool, connect: Callable[[], sqlite3.Connection],
                              *, shared=None, park_new: bool = True, prepare=None, admission_wait_seconds=None,
                              _recovery_checked: bool = False, scope_tag=None,
                              verified_identity: tuple[int, int] | None = None) -> Iterator[sqlite3.Connection]:
    """为已有代次门的工厂选择原请求缓存、短连接和结构错误清理；shared 与 prepare 见 scoped_connection（S3-11a/b）。"""
    if not _recovery_checked and runtime_db_recovery_pending(path) and not runtime_db_exclusive_owned(path):
        retire_idle_runtime_connections(path)
        raise RuntimeDatabaseDeferred("recovery_pending")
    try:
        scope = _SQLITE_ACTIVE_SCOPE.get()
        if shared is not None:
            connect = _shared_connector(Path(os.path.abspath(path)), read_only, shared, connect, park_new=park_new)
        if scope is not None and _scope_owned(scope):
            # 每次借用都重新设忙等的工厂可按开启方复用，不必跨请求保留。独立预算仍按原超时隔离。
            tag = shared if shared is not None else scope_tag
            key = _GuardedKey(scope.pid, scope.thread_id, Path(os.path.abspath(path)), read_only,
                              tag, admission_wait_seconds if tag is None else None)
            with _scope_connection(scope, key, connect, verified_identity=verified_identity) as conn:
                if prepare is not None:
                    _prepare_borrow(conn, prepare)
                yield conn
            return
        if shared is not None:
            with _shared_short_connection(connect) as conn:
                if prepare is not None:
                    prepare(conn)
                yield conn
            return
        with _short_connection(connect) as conn:
            if prepare is not None:
                prepare(conn)
            yield conn
    except BaseException as error:
        if sqlite_error_details(error).get("category") == "structural":
            _cleanup_preserving_error(lambda: request_runtime_db_recovery(path, reason="sqlite_structural_error"), error)
        raise
    finally:
        sqlite_pool.resume_wal_checkpoint(path)


def retire_scoped_database(path: Path) -> bool:
    """发布恢复意图并退役本线程闲置连接；返回值不能代替跨进程 EX 证明。"""
    sqlite_pool.invalidate(path)
    request_runtime_db_recovery(path)
    return retire_idle_runtime_connections(path)
